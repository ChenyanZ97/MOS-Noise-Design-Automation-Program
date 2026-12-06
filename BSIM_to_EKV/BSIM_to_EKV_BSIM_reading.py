#!/usr/bin/env python3
"""
Utilities for reading BSIM .l files and extracting model metadata blocks.
"""

import argparse
import ast
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

from BSIM_to_EKV.BSIM_to_EKV_Configuration import (
    PROJECT_ROOT,
    BSIM_LIB_DIR,
    EKV_LIB_DIR,
    WRAPPER_LIB_DIR,
    format_display_path,
    spice_path_reference,
    wrapper_lib_path_for_bsim,
    user_path,
    _ngspice_exe,
    NGSPICE_OP_CFG,
    POLARITY_DEFAULTS,
)

FIELD_PATTERN = re.compile(r"^\*\s*([A-Za-z0-9 ._/-]+?)\s*:\s*(.*?)\s*$")
TARGET_FIELD_KEYS = (
    "PROCESS",
    "MODEL",
    "DOC. NO.",
    "VERSION",
    "DATE",
    "HSPICE VERSION",
)
LIB_LINE_PATTERN = re.compile(
    r"^\*\s*(?:(?:\d+|[A-Za-z])\.)?\s*LIB\s+([A-Za-z0-9_]+)\s*:?\s*(.*?)\s*$",
    re.IGNORECASE,
)
SECTION_LINE_PATTERN = re.compile(r"^\*\s*(\d+)\.\s*(.*?)\s*$")
LIB_DECL_PATTERN = re.compile(r"^\s*\.LIB\s+([A-Za-z0-9_.$]+)\b")
ENDL_DECL_PATTERN = re.compile(r"^\s*\.ENDL\s+([A-Za-z0-9_.$]+)\b")
MODEL_DECL_PATTERN = re.compile(r"^\s*\.MODEL\s+([^\s(]+)\s+([^\s(]+)", re.IGNORECASE)
SUBCKT_NAME_PATTERN = re.compile(r"^\s*\.SUBCKT\s+([^\s]+)", re.IGNORECASE)
ENDS_DECL_PATTERN = re.compile(r"^\s*\.ENDS\b", re.IGNORECASE)
ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)(?=(?:\s+[A-Za-z_][A-Za-z0-9_]*\s*=)|$)"
)
SPICE_SUFFIX_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_])([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[TtGgKkMmUuNnPpFf])\b"
)
UNDEFINED_PARAM_PATTERN = re.compile(r"Undefined\s+parameter\s*\[([^\]]+)\]", re.IGNORECASE)
CORNER_PREFIXES = ("TT", "FF", "SS", "SF", "FS")
PARSER_CACHE_VERSION = "1"
WRAPPER_BASE_LINE_PREFIX = "* Base BSIM:"
WRAPPER_MANIFEST_BEGIN_MARK = "* WRAPPER_MANIFEST_BEGIN"
WRAPPER_MANIFEST_END_MARK = "* WRAPPER_MANIFEST_END"
WRAPPER_MANIFEST_VERSION = "1"
PARAM_SETTINGS_BEGIN_MARK = "* PARAM_SETTINGS_BEGIN"
PARAM_SETTINGS_END_MARK = "* PARAM_SETTINGS_END"
WRAPPER_COMBO_MARKER_PREFIX = "* Parser test success for:"
WRAPPER_COMBO_MARKER_PATTERN = re.compile(
    r"^\*\s*Parser\s+test\s+success\s+for:\s*corner\s*=\s*([^,]+?)\s*,\s*"
    r"\(polarity,\s*device\)\s*=\s*\((.*?)\)\s*$",
    re.IGNORECASE,
)
READER_NOTE_LINES = (
    "Version Features:",
    "  Supported:",
    "    - Standard MOS and RFMOS reading",
    "    - Top-level .MODEL discovery",
    "    - .MODEL discovery inside .subckt",
    "  Not Supported:",
    "    - .subckt device initialization without M1-compatible top-level .MODEL",
    "    - Monte Carlo simulation",
)
SPICE_SUFFIX_SCALE = {
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
}
CDBPW_PARAM_CANDIDATES = (
    "cj",
    "cjs",
    "cjd",
    "cjsw",
    "cjsws",
    "cjswd",
    "cjswg",
    "cjswgs",
    "cjswgd",
    "xj",
)
TOX_FIELD_CANDIDATES = ("toxe", "tox", "toxm")


def _dedup_list_keep_order(items):
    out = []
    seen = set()
    for item in items or []:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _signature_mismatch_dir(fitting_log_dir):
    return Path(fitting_log_dir)


def signature_mismatch_file(fitting_log_dir):
    return _signature_mismatch_dir(fitting_log_dir) / "Signature_mismatch.txt"


def init_signature_mismatch_log(fitting_log_dir, refresh=False):
    path = signature_mismatch_file(fitting_log_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    if refresh or (not path.exists()):
        lines = [
            "# Signature mismatch report",
            "# This file stores detailed signature mismatch fields for current run.",
            "# It is refreshed when signature checks start.",
            f"# Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
        ]
        path.write_text("\n".join(lines), encoding="utf-8")
    return path


def read_signature_mismatch_log(fitting_log_dir):
    path = signature_mismatch_file(fitting_log_dir)
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8", errors="ignore")


def _normalize_signature_diff_value(field_name, value, path_formatter=None):
    if value is None:
        return "None"
    text = str(value).strip()
    if not text:
        return text
    field_lower = str(field_name).lower()
    if "path" not in field_lower:
        return text
    if text in ("<missing>", "<expected>", "None"):
        return text
    if "/" not in text and "\\" not in text:
        return text
    if callable(path_formatter):
        try:
            return str(path_formatter(text))
        except Exception:
            return text
    return text


def append_signature_mismatch(
    fitting_log_dir,
    stage_label,
    file_path,
    diffs,
    combo_label=None,
    path_formatter=None,
):
    log_path = init_signature_mismatch_log(fitting_log_dir, refresh=False)
    fmt_path = path_formatter if callable(path_formatter) else (lambda p: str(p))
    lines = []
    if combo_label:
        lines.append(f"[COMBO] {combo_label}")
    lines.append(f"[SIGNATURE] {stage_label} mismatch: {fmt_path(file_path)}")
    if not diffs:
        lines.append("- field=signature old=<missing> new=<expected>")
    else:
        for item in diffs:
            field_name = item.get("field", "")
            old_value = _normalize_signature_diff_value(
                field_name,
                item.get("existing"),
                path_formatter=fmt_path,
            )
            new_value = _normalize_signature_diff_value(
                field_name,
                item.get("expected"),
                path_formatter=fmt_path,
            )
            lines.append(f"- field={field_name} old={old_value} new={new_value}")
    lines.append("")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines))
    return log_path


def _extract_path_token(input_spec):
    """Extract file path token from raw path or '.lib ...' statement."""
    text = str(input_spec).strip()
    if not text:
        raise ValueError("Empty BSIM input.")
    if text.lower().startswith(".lib"):
        rest = text[4:].strip()
        tokens = shlex.split(rest) if rest else []
        if not tokens:
            raise ValueError(f"Invalid .lib statement: {input_spec}")
        return tokens[0]
    return text


def resolve_bsim_reading_path(input_spec):
    """
    Resolve a BSIM file path.

    Priority:
    1) Absolute path
    2) Relative to current working directory
    3) Relative to <main folder>
    4) <main folder>\\lib\\BSIM\\<file>
    """
    token = _extract_path_token(input_spec).strip().strip('"').strip("'")
    raw_path = user_path(token)

    candidates = []
    if raw_path.is_absolute():
        candidates.append(raw_path)
    else:
        candidates.append(Path.cwd().joinpath(raw_path))
        candidates.append(PROJECT_ROOT.joinpath(raw_path))

        base_name = raw_path.name
        if not raw_path.suffix:
            base_names = [base_name + ".l", base_name]
        else:
            base_names = [base_name]
        for name in base_names:
            candidates.append(BSIM_LIB_DIR.joinpath(name))

    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()

    searched = "\n".join(f"  - {p}" for p in candidates)
    raise FileNotFoundError(
        f"BSIM file not found for input: {input_spec}\nSearched:\n{searched}"
    )


def _hash_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sanitize_spice_model_name(name, existing=None):
    existing = set(existing or set())
    token = re.sub(r"[^A-Za-z0-9_]", "_", str(name).strip())
    token = re.sub(r"_+", "_", token).strip("_")
    if not token:
        token = "model"
    if token[0].isdigit():
        token = f"m_{token}"
    base = token
    idx = 2
    while token.upper() in existing:
        token = f"{base}_{idx}"
        idx += 1
    return token


def _is_safe_model_name_for_parser(name):
    text = str(name).strip()
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", text):
        return True
    # Preserve foundry-style binned local names such as nch.1/nch.2.
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\.[0-9]+$", text):
        return True
    return False


def _model_root_name(model_name):
    text = str(model_name).strip()
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*\.[0-9]+$", text):
        return text.split(".", 1)[0].strip()
    return text


def _normalize_model_declarations(text):
    aliases = {}
    used = set()
    out_lines = []
    for raw in str(text).splitlines():
        match = MODEL_DECL_PATTERN.match(raw)
        if not match:
            out_lines.append(raw)
            continue
        old_name = match.group(1).strip()
        if _is_safe_model_name_for_parser(old_name):
            used.add(old_name.upper())
            out_lines.append(raw)
            continue
        new_name = aliases.get(old_name)
        if not new_name:
            new_name = _sanitize_spice_model_name(old_name, used)
            aliases[old_name] = new_name
            used.add(new_name.upper())
        out_lines.append(raw[: match.start(1)] + new_name + raw[match.end(1) :])
    suffix = "\n" if str(text).endswith("\n") else ""
    return "\n".join(out_lines) + suffix, aliases


def _contains_corner_sections(path):
    try:
        sections = _parse_sections_cached(Path(path).resolve(), {}, {})
    except Exception:
        return False
    return any(_is_corner_lib_name(name) for name in sections.keys())


def _render_prepared_root(source_id, payload_name):
    return "\n".join(
        [
            f"* Parser-prepared root .l for: {source_id}",
            "* Generated from raw BSIM input. Do not edit by hand.",
            "",
            ".LIB TT",
            f'.lib "{payload_name}" MOS_MODELS',
            ".ENDL TT",
            "",
        ]
    )


def prepare_bsim_parser_input(input_spec, force=False):
    """
    Prepare a raw BSIM-like input for parser-facing commands.

    Returns dict keys:
    raw_path, parser_path, payload_path, manifest_path, changed, alias_map.
    """
    raw_path = resolve_bsim_reading_path(input_spec)
    package_source_path = raw_path
    raw_hash = _hash_file(raw_path)
    raw_text = raw_path.read_text(encoding="utf-8", errors="replace").lstrip("\ufeff")
    normalized_text, alias_map = _normalize_model_declarations(raw_text)
    has_corner_sections = _contains_corner_sections(raw_path)

    if (not force) and has_corner_sections and not alias_map:
        return {
            "raw_path": raw_path,
            "package_source_path": package_source_path,
            "parser_path": package_source_path,
            "payload_path": None,
            "manifest_path": None,
            "changed": False,
            "alias_map": {},
            "reason": "input already matches parser-facing structure",
        }

    safe_stem = _sanitize_spice_model_name(raw_path.stem)
    cache_dir = (
        WRAPPER_LIB_DIR
        / ".parser_cache"
        / f"{safe_stem}_{raw_hash[:12]}_v{PARSER_CACHE_VERSION}"
    )
    cache_dir.mkdir(parents=True, exist_ok=True)
    parser_path = cache_dir / f"{safe_stem}.l"
    manifest_path = cache_dir / "parser_preprocess_manifest.json"

    if has_corner_sections:
        payload_path = None
        parser_path.write_text(normalized_text, encoding="utf-8")
    else:
        payload_path = cache_dir / f"{safe_stem}_payload.l"
        payload_text = "\n".join(
            [
                f"* Parser-prepared payload for: {raw_path.name}",
                "* MODEL_ALIAS entries describe raw-name to parser-name normalization.",
                *[f"* MODEL_ALIAS: {old} -> {new}" for old, new in sorted(alias_map.items())],
                "",
                ".LIB MOS_MODELS",
                normalized_text.rstrip(),
                ".ENDL MOS_MODELS",
                "",
            ]
        )
        payload_path.write_text(payload_text, encoding="utf-8")
        parser_path.write_text(_render_prepared_root(safe_stem, payload_path.name), encoding="utf-8")

    manifest = {
        "version": PARSER_CACHE_VERSION,
        "raw_path": str(raw_path),
        "package_source_path": str(package_source_path),
        "raw_sha256": raw_hash,
        "parser_path": str(parser_path),
        "payload_path": str(payload_path) if payload_path else "",
        "has_corner_sections": bool(has_corner_sections),
        "model_aliases": alias_map,
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "raw_path": raw_path,
        "package_source_path": package_source_path,
        "parser_path": parser_path,
        "payload_path": payload_path,
        "manifest_path": manifest_path,
        "changed": True,
        "alias_map": alias_map,
        "reason": "normalized raw input for parser-facing commands",
    }


def _is_comment_or_blank(line):
    stripped = line.strip()
    return stripped == "" or stripped.startswith("*")


def _is_star_bar(line):
    stripped = line.strip()
    if not stripped.startswith("*"):
        return False
    content = stripped.lstrip("*").strip()
    if not content:
        return False
    # Typical banner line: long run of stars
    return set(content) == {"*"} and len(content) >= 8


def _parse_fields(block_lines):
    fields = {}
    for line in block_lines:
        match = FIELD_PATTERN.match(line.rstrip("\n"))
        if match:
            key = match.group(1).strip()
            value = match.group(2).strip()
            key_upper = re.sub(r"\s+", " ", key.upper()).strip()
            for target in TARGET_FIELD_KEYS:
                if key_upper.startswith(target):
                    fields[target] = value
                    break
    return fields


def _format_table(rows, headers, indent="  "):
    if not rows:
        return []
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(str(cell)))
    header_line = f"{indent}" + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    sep_line = f"{indent}" + "  ".join("-" * widths[i] for i in range(len(headers)))
    out = [header_line, sep_line]
    for row in rows:
        out.append(f"{indent}" + "  ".join(str(cell).ljust(widths[i]) for i, cell in enumerate(row)))
    return out


def _split_corner(corner_name):
    upper = str(corner_name).upper()
    for idx, prefix in enumerate(CORNER_PREFIXES):
        if upper == prefix:
            return idx, "", upper
        token = f"{prefix}_"
        if upper.startswith(token):
            return idx, upper[len(prefix):], upper
    return len(CORNER_PREFIXES), upper, upper


def _corner_sort_key(corner_name):
    prefix_idx, suffix, upper = _split_corner(corner_name)
    return (suffix, prefix_idx, upper)


def _entry_sort_key(entry):
    polarity = str(entry.get("polarity", "")).strip().upper()
    polarity_rank = 0 if polarity == "NMOS" else 1 if polarity == "PMOS" else 2
    device = str(entry.get("device", "")).strip()
    return (
        polarity_rank,
        len(device),
        device.upper(),
        _corner_sort_key(entry.get("corner", "")),
    )


def _summarize_model_corners(model_corner_pairs):
    model_to_corners = {}
    for model_name, corner_name in model_corner_pairs:
        model_to_corners.setdefault(model_name, set()).add(str(corner_name).upper())

    summary_rows = []
    for model_name in sorted(model_to_corners.keys(), key=lambda x: str(x).upper()):
        corners = sorted(model_to_corners[model_name], key=_corner_sort_key)
        summary_rows.append((model_name, "/".join(corners)))
    return summary_rows


def _definition_source_label(normal_present, mac_subckts):
    parts = []
    if normal_present:
        parts.append(".MODEL")
    mac_list = sorted({str(x).strip() for x in (mac_subckts or []) if str(x).strip()}, key=str.upper)
    if mac_list:
        parts.append(f".subckt: {'/'.join(mac_list)} with .MODEL")
    return " + ".join(parts) if parts else "-"


def _merge_entries_for_compact_table(entries):
    """
    Merge rows for display:
    same model + same definition source -> merged corner list.
    """
    grouped = {}
    for e in entries:
        model = str(e.get("device", "")).strip()
        corner = str(e.get("corner", "")).strip().upper()
        source = str(e.get("definition_source", "")).strip()
        if not source:
            source = _definition_source_label(
                bool(e.get("normal_present")),
                e.get("mac_subckts", []),
            )
        polarity = str(e.get("polarity", "")).strip().upper()
        key = (model.upper(), source, polarity)
        rec = grouped.get(key)
        if rec is None:
            rec = {"model": model, "corners": set(), "definition_source": source}
            grouped[key] = rec
        if corner:
            rec["corners"].add(corner)

    merged = []
    for rec in grouped.values():
        corners = sorted(rec["corners"], key=_corner_sort_key)
        merged.append(
            {
                "model": rec["model"],
                "corner": "/".join(corners),
                "definition_source": rec["definition_source"] or "-",
            }
        )

    merged.sort(key=lambda x: (str(x["model"]).upper(), _corner_sort_key(x["corner"].split("/")[0])))
    return merged


def _is_rf_pair(model_name, corner_name):
    model_upper = str(model_name).upper()
    corner_upper = str(corner_name).upper()
    return ("RFMOS" in corner_upper) or ("_RF" in model_upper) or ("RF33" in model_upper)


def _is_corner_lib_name(lib_name):
    upper = lib_name.upper()
    if not any(upper == c or upper.startswith(f"{c}_") for c in CORNER_PREFIXES):
        return False
    # Keep Monte-Carlo corners excluded.
    if "MC" in upper:
        return False
    return True


def _is_mos_lib_candidate(lib_name):
    upper = lib_name.upper()
    if "MOS" not in upper:
        return False
    if "MC" in upper:
        return False
    if "DIO" in upper:
        return False
    return True


def _strip_inline_comment(line):
    for sep in (";", "$"):
        if sep in line:
            line = line.split(sep, 1)[0]
    return line.rstrip()


def _parse_lib_sections(lines):
    """
    Parse section declarations in one .l file.

    Returns:
    - dict: UPPER_SECTION_NAME -> list of section records
      record: {"name": original_name, "start_line": int, "end_line": int}
    """
    sections = {}
    stack = []

    for idx, raw in enumerate(lines, start=1):
        stripped = raw.lstrip()
        if not stripped or stripped.startswith("*"):
            continue

        lib_match = LIB_DECL_PATTERN.match(stripped)
        if lib_match:
            name = lib_match.group(1)
            stack.append((name, idx))
            continue

        endl_match = ENDL_DECL_PATTERN.match(stripped)
        if not endl_match:
            continue

        endl_name = endl_match.group(1)
        match_pos = None
        for pos in range(len(stack) - 1, -1, -1):
            if stack[pos][0].upper() == endl_name.upper():
                match_pos = pos
                break
        if match_pos is None:
            continue

        start_name, start_line = stack[match_pos]
        stack = stack[:match_pos]
        key = start_name.upper()
        sections.setdefault(key, []).append(
            {"name": start_name, "start_line": start_line, "end_line": idx}
        )

    return sections


def _parse_lib_include(line):
    """
    Parse a .lib include statement in a section body.

    Supported forms:
    - .lib 'file.l' SECTION
    - .lib SECTION
    """
    stripped = line.lstrip()
    if not stripped or stripped.startswith("*"):
        return None
    if not stripped.lower().startswith(".lib"):
        return None

    payload = _strip_inline_comment(stripped)
    try:
        tokens = shlex.split(payload, posix=True)
    except ValueError:
        tokens = payload.split()

    if not tokens or tokens[0].lower() != ".lib" or len(tokens) < 2:
        return None

    if len(tokens) == 2:
        return {"file": None, "section": tokens[1]}
    return {"file": tokens[1], "section": tokens[2]}


def _resolve_include_file(base_file, include_file):
    """Resolve include file token relative to current file and common BSIM folders."""
    if not include_file:
        return Path(base_file).resolve()

    token = str(include_file).strip().strip('"').strip("'")
    raw = user_path(token)
    if raw.is_absolute() and raw.exists():
        return raw.resolve()

    candidates = []
    base_file = Path(base_file).resolve()
    candidates.append(base_file.parent.joinpath(raw).resolve())
    candidates.append(PROJECT_ROOT.joinpath(raw).resolve())
    candidates.append(PROJECT_ROOT.joinpath("lib", "BSIM", raw.name).resolve())
    candidates.append(PROJECT_ROOT.joinpath("cir", "BSIM", raw.name).resolve())

    for cand in candidates:
        if cand.exists() and cand.is_file():
            return cand
    return candidates[0]


def _load_lines_cached(file_path, cache):
    p = Path(file_path).resolve()
    key = str(p)
    if key not in cache:
        cache[key] = p.read_text(encoding="utf-8", errors="ignore").splitlines()
    return cache[key]


def _parse_sections_cached(file_path, lines_cache, section_cache):
    p = Path(file_path).resolve()
    key = str(p)
    if key not in section_cache:
        lines = _load_lines_cached(p, lines_cache)
        section_cache[key] = _parse_lib_sections(lines)
    return section_cache[key]


def _is_solution_wrapper_file(file_path):
    name = Path(file_path).name.lower()
    return name.endswith("_wrapper.l")


def _read_wrapper_base_token(wrapper_file, lines_cache):
    lines = _load_lines_cached(wrapper_file, lines_cache)
    for raw in lines:
        stripped = raw.strip()
        if not stripped.startswith("*"):
            continue
        upper = stripped.upper()
        if not upper.startswith(WRAPPER_BASE_LINE_PREFIX.upper()):
            continue
        token = stripped.split(":", 1)[1].strip() if ":" in stripped else ""
        if token:
            return token
    return ""


def _resolve_wrapper_base_file(wrapper_file, lines_cache):
    wrapper = Path(wrapper_file).resolve()
    token = _read_wrapper_base_token(wrapper, lines_cache)
    if token:
        candidate = _resolve_include_file(wrapper, token)
        if candidate.exists() and candidate.is_file():
            return candidate.resolve()

    stem = wrapper.stem
    suffix = "_wrapper"
    if stem.lower().endswith(suffix):
        base_name = stem[: -len(suffix)] + ".l"
        fallback = wrapper.parent.joinpath(base_name)
        if fallback.exists() and fallback.is_file():
            return fallback.resolve()
    return None


def _resolve_wrapper_corner_include_target(wrapper_file, corner_name, lines_cache, section_cache):
    wrapper_sections = _parse_sections_cached(wrapper_file, lines_cache, section_cache)
    wrapper_lines = _load_lines_cached(wrapper_file, lines_cache)
    corner_ranges = wrapper_sections.get(str(corner_name).upper(), [])
    for sec in corner_ranges:
        start = max(sec["start_line"], 1)
        end = min(sec["end_line"], len(wrapper_lines))
        for lineno in range(start, end + 1):
            include = _parse_lib_include(wrapper_lines[lineno - 1])
            if not include:
                continue
            include_section = str(include.get("section", "")).strip()
            if include_section.upper() != str(corner_name).upper():
                continue
            include_file = include.get("file")
            if not include_file:
                continue
            target = _resolve_include_file(wrapper_file, include_file)
            if target.exists() and target.is_file():
                return target.resolve()
    return None


def _resolve_geometry_source_file(root_file, corner_name, lines_cache, section_cache):
    root = Path(root_file).resolve()
    if not _is_solution_wrapper_file(root):
        return root, str(corner_name).strip()

    corner = str(corner_name).strip()
    include_target = _resolve_wrapper_corner_include_target(root, corner, lines_cache, section_cache)
    if include_target is not None:
        return include_target, corner

    base_file = _resolve_wrapper_base_file(root, lines_cache)
    if base_file is not None:
        return base_file, corner
    return root, corner


def _validate_scan_mode(scan_mode):
    mode = str(scan_mode).strip().lower()
    if mode not in ("top_only", "subckt_only", "both"):
        raise ValueError(f"Unsupported scan mode: {scan_mode}")
    return mode


def _scan_models_from_section(
    file_path, section_name, lines_cache, section_cache, scan_mode="top_only"
):
    """
    Scan NMOS/PMOS .MODEL declarations in a section.

    scan_mode:
    - top_only: only top-level .MODEL (exclude inside .subckt ... .ends)
    - subckt_only: only .MODEL inside .subckt ... .ends
    - both: collect both and annotate source presence

    Returns:
    - dict:
      ROOT_UPPER -> {
         "device": original root name,
         "polarity": "NMOS"/"PMOS",
         "normal_present": bool,
         "mac_subckts": set(str),
      }
    """
    mode = _validate_scan_mode(scan_mode)
    section_map = _parse_sections_cached(file_path, lines_cache, section_cache)
    ranges = section_map.get(section_name.upper(), [])
    if not ranges:
        return {}

    lines = _load_lines_cached(file_path, lines_cache)
    models = {}
    for sec in ranges:
        start = max(sec["start_line"], 1)
        end = min(sec["end_line"], len(lines))
        subckt_stack = []
        for lineno in range(start, end + 1):
            raw = lines[lineno - 1]
            stripped = raw.lstrip()
            if stripped.startswith("*"):
                continue
            subckt_match = SUBCKT_NAME_PATTERN.match(stripped)
            if subckt_match:
                subckt_stack.append(subckt_match.group(1).strip())
                continue
            if ENDS_DECL_PATTERN.match(stripped):
                if subckt_stack:
                    subckt_stack.pop()
                continue
            match = MODEL_DECL_PATTERN.match(raw)
            if not match:
                continue
            model_name = match.group(1).strip()
            model_type = match.group(2).strip().upper()
            if model_type not in ("NMOS", "PMOS"):
                continue
            root = _model_root_name(model_name)
            if not root:
                continue

            in_subckt = len(subckt_stack) > 0
            if mode == "top_only" and in_subckt:
                continue
            if mode == "subckt_only" and not in_subckt:
                continue

            root_key = root.upper()
            info = models.get(root_key)
            if info is None:
                info = {
                    "device": root,
                    "polarity": model_type,
                    "normal_present": False,
                    "mac_subckts": set(),
                }
                models[root_key] = info
            if not in_subckt:
                info["normal_present"] = True
            else:
                subckt_name = subckt_stack[-1].strip() if subckt_stack else "<anonymous>"
                if subckt_name:
                    info["mac_subckts"].add(subckt_name)
    return models


def _collect_models_from_section(
    file_path, section_name, lines_cache, section_cache, scan_mode="top_only"
):
    """
    Compatibility wrapper.

    Returns:
    - dict: model root -> polarity
    """
    scanned = _scan_models_from_section(
        file_path=file_path,
        section_name=section_name,
        lines_cache=lines_cache,
        section_cache=section_cache,
        scan_mode=scan_mode,
    )
    return {info["device"]: info["polarity"] for info in scanned.values()}


def _normalize_model_polarity(polarity):
    text = str(polarity).strip().upper()
    if text in ("NMOS", "NCH"):
        return "NMOS"
    if text in ("PMOS", "PCH"):
        return "PMOS"
    raise ValueError(f"Unsupported polarity: {polarity}")


def _replace_spice_engineering_suffix(expr_text):
    def _repl(match):
        number = match.group(1)
        suffix = match.group(2).lower()
        scale = SPICE_SUFFIX_SCALE[suffix]
        return f"({number}*{scale})"

    return SPICE_SUFFIX_PATTERN.sub(_repl, expr_text)


def _register_unknown_identifier_warning(warnings_map, name, source, section, expression):
    key = str(name).strip().lower()
    if not key or key in warnings_map:
        return
    expr_summary = str(expression).strip()
    if len(expr_summary) > 120:
        expr_summary = expr_summary[:117] + "..."
    warnings_map[key] = {
        "variable": str(name).strip(),
        "source": str(source).strip(),
        "section": str(section).strip() if section else "",
        "expression": expr_summary,
        "message": (
            "This identifier may belong to Monte Carlo, mismatch, or geometry effects; "
            "it is not considered in this flow and is treated as 0."
        ),
    }


def _eval_ast_numeric(node, symbols, allow_unknown_as_zero=False, unknown_names=None):
    if isinstance(node, ast.Expression):
        return _eval_ast_numeric(
            node.body,
            symbols,
            allow_unknown_as_zero=allow_unknown_as_zero,
            unknown_names=unknown_names,
        )
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (int, float)):
            return float(node.value)
        raise ValueError(f"Unsupported constant: {node.value!r}")
    if isinstance(node, ast.BinOp):
        left = _eval_ast_numeric(
            node.left,
            symbols,
            allow_unknown_as_zero=allow_unknown_as_zero,
            unknown_names=unknown_names,
        )
        right = _eval_ast_numeric(
            node.right,
            symbols,
            allow_unknown_as_zero=allow_unknown_as_zero,
            unknown_names=unknown_names,
        )
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return left / right
        if isinstance(node.op, ast.Pow):
            return left**right
        raise ValueError(f"Unsupported operator: {type(node.op).__name__}")
    if isinstance(node, ast.UnaryOp):
        value = _eval_ast_numeric(
            node.operand,
            symbols,
            allow_unknown_as_zero=allow_unknown_as_zero,
            unknown_names=unknown_names,
        )
        if isinstance(node.op, ast.UAdd):
            return +value
        if isinstance(node.op, ast.USub):
            return -value
        raise ValueError(f"Unsupported unary operator: {type(node.op).__name__}")
    if isinstance(node, ast.Name):
        name = node.id
        lname = name.lower()
        if name in symbols:
            return float(symbols[name])
        if lname in symbols:
            return float(symbols[lname])
        if lname == "pi":
            return math.pi
        if lname == "e":
            return math.e
        if allow_unknown_as_zero:
            if unknown_names is not None:
                unknown_names.add(name)
            return 0.0
        raise NameError(f"Unknown identifier: {name}")
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise ValueError("Only direct function calls are allowed.")
        fname = node.func.id.lower()
        args = [
            _eval_ast_numeric(
                arg,
                symbols,
                allow_unknown_as_zero=allow_unknown_as_zero,
                unknown_names=unknown_names,
            )
            for arg in node.args
        ]

        funcs = {
            "abs": abs,
            "max": max,
            "min": min,
            "int": lambda x: float(int(x)),
            "sqrt": math.sqrt,
            "log": math.log,
            "exp": math.exp,
            "tanh": math.tanh,
            "atan": math.atan,
            "pow": math.pow,
            "pwr": math.pow,
            "sgn": lambda x: 1.0 if x > 0 else (-1.0 if x < 0 else 0.0),
        }
        if fname not in funcs:
            raise ValueError(f"Unsupported function: {fname}")
        return float(funcs[fname](*args))

    raise ValueError(f"Unsupported AST node: {type(node).__name__}")


def _evaluate_spice_expression(expr_text, symbols, allow_unknown_as_zero=False, unknown_names=None):
    expr = str(expr_text).strip()
    if not expr:
        raise ValueError("Empty expression.")

    if len(expr) >= 2 and expr[0] == "'" and expr[-1] == "'":
        expr = expr[1:-1].strip()
    if len(expr) >= 2 and expr[0] == '"' and expr[-1] == '"':
        expr = expr[1:-1].strip()

    expr = expr.replace("^", "**")
    expr = _replace_spice_engineering_suffix(expr)

    tree = ast.parse(expr, mode="eval")
    return float(
        _eval_ast_numeric(
            tree,
            symbols,
            allow_unknown_as_zero=allow_unknown_as_zero,
            unknown_names=unknown_names,
        )
    )


def _identifier_names_from_spice_expression(expr_text):
    expr = str(expr_text).strip()
    if len(expr) >= 2 and expr[0] == "'" and expr[-1] == "'":
        expr = expr[1:-1].strip()
    if len(expr) >= 2 and expr[0] == '"' and expr[-1] == '"':
        expr = expr[1:-1].strip()
    expr = expr.replace("^", "**")
    expr = _replace_spice_engineering_suffix(expr)
    try:
        tree = ast.parse(expr, mode="eval")
    except Exception:
        return []
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.append(node.id)
    return _dedup_list_keep_order(names)


def _expression_has_numeric_literal(expr_text):
    expr = str(expr_text).strip()
    if len(expr) >= 2 and expr[0] == "'" and expr[-1] == "'":
        expr = expr[1:-1].strip()
    if len(expr) >= 2 and expr[0] == '"' and expr[-1] == '"':
        expr = expr[1:-1].strip()
    expr = expr.replace("^", "**")
    expr = _replace_spice_engineering_suffix(expr)
    try:
        tree = ast.parse(expr, mode="eval")
    except Exception:
        return bool(re.search(r"(?<![A-Za-z_])\d", expr))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return True
    return False


def _parse_assignments_from_lines(lines):
    assignments = {}
    for raw in lines:
        line = _strip_inline_comment(raw).strip()
        if not line:
            continue
        if line.lstrip().startswith("*"):
            continue
        if line.lower().startswith(".param"):
            line = line[6:].strip()
        elif line.startswith("+"):
            line = line[1:].strip()
        if not line:
            continue

        for match in ASSIGNMENT_PATTERN.finditer(line):
            key = match.group(1).strip().lower()
            value = match.group(2).strip()
            assignments[key] = value
    return assignments


def _collect_param_assignments_from_section(file_path, section_name, lines_cache, section_cache):
    section_map = _parse_sections_cached(file_path, lines_cache, section_cache)
    ranges = section_map.get(str(section_name).upper(), [])
    if not ranges:
        return {}, {}

    lines = _load_lines_cached(file_path, lines_cache)
    assignments = {}
    contexts = {}

    for sec in ranges:
        start = max(sec["start_line"], 1)
        end = min(sec["end_line"], len(lines))
        lineno = start
        while lineno <= end:
            raw = lines[lineno - 1]
            stripped = raw.lstrip()
            if stripped.lower().startswith(".param"):
                block = [raw]
                lineno += 1
                while lineno <= end:
                    nxt = lines[lineno - 1]
                    if nxt.lstrip().startswith("+"):
                        block.append(nxt)
                        lineno += 1
                        continue
                    break
                parsed = _parse_assignments_from_lines(block)
                for key, value in parsed.items():
                    assignments[key] = value
                    contexts[key] = {
                        "source": f"param {key}",
                        "section": sec["name"],
                        "expression": value,
                    }
                continue
            lineno += 1
    return assignments, contexts


def _resolve_param_assignments(
    raw_assignments,
    allow_unknown_as_zero=False,
    unknown_warnings_map=None,
    contexts=None,
):
    resolved = {}
    pending = dict(raw_assignments)
    errors = []
    contexts = contexts or {}

    for _ in range(len(pending) + 5):
        progress = False
        for key in list(pending.keys()):
            expr = pending[key]
            unknown_names = set()
            try:
                resolved[key] = _evaluate_spice_expression(
                    expr,
                    resolved,
                    allow_unknown_as_zero=allow_unknown_as_zero,
                    unknown_names=unknown_names,
                )
            except NameError:
                continue
            except Exception as exc:
                errors.append({"key": key, "expression": expr, "error": str(exc)})
                del pending[key]
                progress = True
                continue
            if allow_unknown_as_zero and unknown_warnings_map is not None:
                context = contexts.get(key, {})
                for ident in sorted(unknown_names):
                    _register_unknown_identifier_warning(
                        unknown_warnings_map,
                        name=ident,
                        source=context.get("source", f"param {key}"),
                        section=context.get("section", ""),
                        expression=context.get("expression", expr),
                    )
            del pending[key]
            progress = True
        if not progress:
            break
    return resolved, pending, errors


def _iter_corner_mos_targets(root_file, corner_name, lines_cache, section_cache):
    scan_file, scan_corner = _resolve_geometry_source_file(
        root_file,
        corner_name,
        lines_cache,
        section_cache,
    )
    root_sections = _parse_sections_cached(scan_file, lines_cache, section_cache)
    root_lines = _load_lines_cached(scan_file, lines_cache)
    targets = []

    corner_ranges = root_sections.get(str(scan_corner).upper(), [])
    for sec in corner_ranges:
        start = max(sec["start_line"], 1)
        end = min(sec["end_line"], len(root_lines))
        for lineno in range(start, end + 1):
            include = _parse_lib_include(root_lines[lineno - 1])
            if not include:
                continue
            mos_section = include["section"]
            if not _is_mos_lib_candidate(mos_section):
                continue
            target_file = _resolve_include_file(scan_file, include["file"])
            targets.append((target_file, mos_section))
    return {
        "targets": targets,
        "scan_file": Path(scan_file).resolve(),
        "scan_corner": str(scan_corner).strip(),
    }


def _extract_model_bounds_from_section(
    file_path,
    section_name,
    device_root,
    polarity,
    lines_cache,
    section_cache,
    symbols,
    unknown_warnings_map=None,
    scan_mode="top_only",
):
    mode = _validate_scan_mode(scan_mode)
    section_map = _parse_sections_cached(file_path, lines_cache, section_cache)
    ranges = section_map.get(str(section_name).upper(), [])
    if not ranges:
        return {"ok": True, "entries": [], "reason": ""}

    lines = _load_lines_cached(file_path, lines_cache)
    expected_polarity = _normalize_model_polarity(polarity)
    device_root_upper = str(device_root).upper()
    entries = []

    for sec in ranges:
        start = max(sec["start_line"], 1)
        end = min(sec["end_line"], len(lines))
        subckt_stack = []
        lineno = start
        while lineno <= end:
            raw = lines[lineno - 1]
            stripped = raw.lstrip()
            if stripped.startswith("*"):
                lineno += 1
                continue
            subckt_match = SUBCKT_NAME_PATTERN.match(stripped)
            if subckt_match:
                subckt_stack.append(subckt_match.group(1).strip())
                lineno += 1
                continue
            if ENDS_DECL_PATTERN.match(stripped):
                if subckt_stack:
                    subckt_stack.pop()
                lineno += 1
                continue

            in_subckt = len(subckt_stack) > 0
            if mode == "top_only" and in_subckt:
                lineno += 1
                continue
            if mode == "subckt_only" and not in_subckt:
                lineno += 1
                continue

            match = MODEL_DECL_PATTERN.match(raw)
            if not match:
                lineno += 1
                continue

            model_name = match.group(1).strip()
            model_type = match.group(2).strip().upper()
            root = _model_root_name(model_name).upper()
            block = [raw]
            lineno += 1
            while lineno <= end and lines[lineno - 1].lstrip().startswith("+"):
                block.append(lines[lineno - 1])
                lineno += 1

            if model_type != expected_polarity or root != device_root_upper:
                continue

            params = _parse_assignments_from_lines(block)
            key_map = {k.lower(): v for k, v in params.items()}
            missing = [k for k in ("lmin", "lmax", "wmin", "wmax") if k not in key_map]
            if missing:
                return {
                    "ok": False,
                    "entries": [],
                    "reason": f"Model {model_name} missing keys: {missing}",
                }

            eval_result = {}
            try:
                for key in ("lmin", "lmax", "wmin", "wmax"):
                    unknown_names = set()
                    eval_result[key] = _evaluate_spice_expression(
                        key_map[key],
                        symbols,
                        allow_unknown_as_zero=True,
                        unknown_names=unknown_names,
                    )
                    if unknown_warnings_map is not None:
                        for ident in sorted(unknown_names):
                            _register_unknown_identifier_warning(
                                unknown_warnings_map,
                                name=ident,
                                source=f"model {model_name}:{key}",
                                section=sec["name"],
                                expression=key_map[key],
                            )
            except Exception as exc:
                return {
                    "ok": False,
                    "entries": [],
                    "reason": f"Model {model_name} expression evaluation failed: {exc}",
                }

            params_eval = {}
            params_raw = {}
            for key in CDBPW_PARAM_CANDIDATES:
                if key not in key_map:
                    continue
                params_raw[key] = key_map[key]
                unknown_names = set()
                try:
                    params_eval[key] = _evaluate_spice_expression(
                        key_map[key],
                        symbols,
                        allow_unknown_as_zero=True,
                        unknown_names=unknown_names,
                    )
                except Exception:
                    continue
                if unknown_warnings_map is not None:
                    for ident in sorted(unknown_names):
                        _register_unknown_identifier_warning(
                            unknown_warnings_map,
                            name=ident,
                            source=f"model {model_name}:{key}",
                            section=sec["name"],
                            expression=key_map[key],
                        )

            entries.append(
                {
                    "model": model_name,
                    "section": sec["name"],
                    "file": str(Path(file_path).resolve()),
                    "scope": "subckt" if in_subckt else "top-level",
                    "subckt": subckt_stack[-1] if in_subckt and subckt_stack else "",
                    "raw": {k: key_map[k] for k in ("lmin", "lmax", "wmin", "wmax")},
                    "eval": eval_result,
                    "params_raw": params_raw,
                    "params_eval": params_eval,
                }
            )
    return {"ok": True, "entries": entries, "reason": ""}


def extract_model_bounds_for_combo(
    bsim_path,
    device_root,
    corner,
    polarity,
):
    """
    Extract adaptive geometry bounds (lmin/lmax/wmin/wmax) for one (device, corner).

    Returns:
    - dict:
      - ok: bool
      - bounds: {lmin,lmax,wmin,wmax} | {}
      - details: list of per-model evaluated bounds
      - warnings: list of unknown identifier warnings
      - reason: error text when ok == False
    """
    try:
        root_file = resolve_bsim_reading_path(str(bsim_path))
    except Exception as exc:
        return {"ok": False, "bounds": {}, "details": [], "warnings": [], "reason": str(exc)}

    lines_cache = {}
    section_cache = {}

    corner_name = str(corner).strip()

    target_info = _iter_corner_mos_targets(root_file, corner_name, lines_cache, section_cache)
    mos_targets = target_info["targets"]
    scan_file = Path(target_info["scan_file"]).resolve()
    scan_corner = str(target_info["scan_corner"]).strip()
    if not mos_targets:
        return {
            "ok": False,
            "bounds": {},
            "details": [],
            "warnings": [],
            "reason": f"No MOS include target found for corner {corner_name}.",
        }

    details = []
    source = "top-level"
    used_subckt_fallback = False
    fallback_subckts = set()
    warnings_map = {}
    corner_params_raw, corner_param_contexts = _collect_param_assignments_from_section(
        scan_file, scan_corner, lines_cache, section_cache
    )
    if scan_file != root_file:
        wrapper_params_raw, wrapper_param_contexts = _collect_param_assignments_from_section(
            root_file, corner_name, lines_cache, section_cache
        )
        corner_params_raw.update(wrapper_params_raw)
        corner_param_contexts.update(wrapper_param_contexts)

    def _collect_details_for_mode(scan_mode):
        mode_details = []
        mode_seen = set()
        for target_file, target_section in mos_targets:
            target_params_raw, target_param_contexts = _collect_param_assignments_from_section(
                target_file, target_section, lines_cache, section_cache
            )
            merged_raw = dict(corner_params_raw)
            merged_raw.update(target_params_raw)
            merged_contexts = dict(corner_param_contexts)
            merged_contexts.update(target_param_contexts)
            symbols, _pending, _param_errors = _resolve_param_assignments(
                merged_raw,
                allow_unknown_as_zero=False,
                unknown_warnings_map=None,
                contexts=merged_contexts,
            )

            model_result = _extract_model_bounds_from_section(
                target_file,
                target_section,
                device_root,
                polarity,
                lines_cache,
                section_cache,
                symbols,
                unknown_warnings_map=warnings_map,
                scan_mode=scan_mode,
            )
            if not model_result["ok"]:
                return {"ok": False, "details": [], "reason": model_result["reason"]}

            for item in model_result["entries"]:
                model_key = (
                    item["file"],
                    item["section"],
                    item["model"],
                    item.get("scope", ""),
                    item.get("subckt", ""),
                )
                if model_key in mode_seen:
                    continue
                mode_seen.add(model_key)
                mode_details.append(item)
        return {"ok": True, "details": mode_details, "reason": ""}

    top_result = _collect_details_for_mode("top_only")
    if not top_result["ok"]:
        return {
            "ok": False,
            "bounds": {},
            "details": [],
            "warnings": sorted(warnings_map.values(), key=lambda x: x["variable"].lower()),
            "reason": top_result["reason"],
        }

    details = top_result["details"]
    if not details:
        subckt_result = _collect_details_for_mode("subckt_only")
        if not subckt_result["ok"]:
            return {
                "ok": False,
                "bounds": {},
                "details": [],
                "warnings": sorted(warnings_map.values(), key=lambda x: x["variable"].lower()),
                "reason": subckt_result["reason"],
            }
        details = subckt_result["details"]
        if details:
            source = "subckt-fallback"
            used_subckt_fallback = True
            for item in details:
                subckt_name = str(item.get("subckt", "")).strip()
                if subckt_name:
                    fallback_subckts.add(subckt_name)

    if not details:
        return {
            "ok": False,
            "bounds": {},
            "details": [],
            "warnings": sorted(warnings_map.values(), key=lambda x: x["variable"].lower()),
            "reason": (
                f"No .MODEL entries found for device={device_root}, corner={corner_name}, "
                f"polarity={polarity} in top-level or .subckt scope."
            ),
        }

    bounds = {
        "lmin": min(item["eval"]["lmin"] for item in details),
        "lmax": max(item["eval"]["lmax"] for item in details),
        "wmin": min(item["eval"]["wmin"] for item in details),
        "wmax": max(item["eval"]["wmax"] for item in details),
    }

    return {
        "ok": True,
        "bounds": bounds,
        "details": details,
        "warnings": sorted(warnings_map.values(), key=lambda x: x["variable"].lower()),
        "source": source,
        "used_subckt_fallback": used_subckt_fallback,
        "fallback_subckts": sorted(fallback_subckts, key=lambda x: x.upper()),
        "reason": "",
    }


def _extract_tox_entries_from_section(
    file_path,
    section_name,
    device_root,
    polarity,
    lines_cache,
    section_cache,
    symbols,
    scan_mode="top_only",
):
    mode = _validate_scan_mode(scan_mode)
    section_map = _parse_sections_cached(file_path, lines_cache, section_cache)
    ranges = section_map.get(str(section_name).upper(), [])
    if not ranges:
        return {"ok": True, "entries": [], "reason": ""}

    lines = _load_lines_cached(file_path, lines_cache)
    expected_polarity = _normalize_model_polarity(polarity)
    device_root_upper = str(device_root).upper()
    entries = []

    for sec in ranges:
        start = max(sec["start_line"], 1)
        end = min(sec["end_line"], len(lines))
        subckt_stack = []
        lineno = start
        while lineno <= end:
            raw = lines[lineno - 1]
            stripped = raw.lstrip()
            if stripped.startswith("*"):
                lineno += 1
                continue
            subckt_match = SUBCKT_NAME_PATTERN.match(stripped)
            if subckt_match:
                subckt_stack.append(subckt_match.group(1).strip())
                lineno += 1
                continue
            if ENDS_DECL_PATTERN.match(stripped):
                if subckt_stack:
                    subckt_stack.pop()
                lineno += 1
                continue

            in_subckt = len(subckt_stack) > 0
            if mode == "top_only" and in_subckt:
                lineno += 1
                continue
            if mode == "subckt_only" and not in_subckt:
                lineno += 1
                continue

            match = MODEL_DECL_PATTERN.match(raw)
            if not match:
                lineno += 1
                continue

            model_name = match.group(1).strip()
            model_type = match.group(2).strip().upper()
            root = _model_root_name(model_name).upper()
            block = [raw]
            lineno += 1
            while lineno <= end and lines[lineno - 1].lstrip().startswith("+"):
                block.append(lines[lineno - 1])
                lineno += 1

            if model_type != expected_polarity or root != device_root_upper:
                continue

            params = _parse_assignments_from_lines(block)
            key_map = {k.lower(): v for k, v in params.items()}
            source_field = next((field for field in TOX_FIELD_CANDIDATES if field in key_map), None)
            if source_field is None:
                continue

            source_expr = key_map[source_field]
            expr_names = _identifier_names_from_spice_expression(source_expr)
            unknown_names = set()
            try:
                value = _evaluate_spice_expression(
                    source_expr,
                    symbols,
                    allow_unknown_as_zero=True,
                    unknown_names=unknown_names,
                )
            except Exception as exc:
                return {
                    "ok": False,
                    "entries": [],
                    "reason": f"Model {model_name} {source_field.upper()} expression evaluation failed: {exc}",
                }

            resolved_terms = {}
            initialized_terms = {}
            for name in expr_names:
                lname = str(name).lower()
                if lname in unknown_names:
                    initialized_terms[name] = 0.0
                elif name in symbols:
                    resolved_terms[name] = float(symbols[name])
                elif lname in symbols:
                    resolved_terms[name] = float(symbols[lname])

            has_numeric_source = bool(resolved_terms) or _expression_has_numeric_literal(source_expr)
            if not has_numeric_source:
                entries.append(
                    {
                        "ok": False,
                        "model": model_name,
                        "section": sec["name"],
                        "file": str(Path(file_path).resolve()),
                        "scope": "subckt" if in_subckt else "top-level",
                        "subckt": subckt_stack[-1] if in_subckt and subckt_stack else "",
                        "source_field": source_field.upper(),
                        "source_expr": source_expr,
                        "resolved_terms": resolved_terms,
                        "initialized_terms": initialized_terms,
                        "value": None,
                        "status": "error:no_numeric_term",
                        "reason": "No numeric literal or resolvable parameter was found in the oxide expression.",
                    }
                )
                continue

            entries.append(
                {
                    "ok": True,
                    "model": model_name,
                    "section": sec["name"],
                    "file": str(Path(file_path).resolve()),
                    "scope": "subckt" if in_subckt else "top-level",
                    "subckt": subckt_stack[-1] if in_subckt and subckt_stack else "",
                    "source_field": source_field.upper(),
                    "source_expr": source_expr,
                    "resolved_terms": resolved_terms,
                    "initialized_terms": initialized_terms,
                    "value": float(value),
                    "status": "exact" if not initialized_terms else "partial_nominal",
                    "reason": "",
                }
            )
    return {"ok": True, "entries": entries, "reason": ""}


def extract_tox_for_combo(
    bsim_path,
    device_root,
    corner,
    polarity,
):
    """
    Extract nominal oxide thickness for one (device, corner).

    The model oxide field priority is TOXE, then TOX, then TOXM. Unknown terms
    in a partially resolvable expression are initialized to 0. If no numeric
    literal or parameter term can be resolved, the result is an error.
    """
    try:
        root_file = resolve_bsim_reading_path(str(bsim_path))
    except Exception as exc:
        return {"ok": False, "value": None, "reason": str(exc), "details": []}

    lines_cache = {}
    section_cache = {}
    corner_name = str(corner).strip()
    target_info = _iter_corner_mos_targets(root_file, corner_name, lines_cache, section_cache)
    mos_targets = target_info["targets"]
    scan_file = Path(target_info["scan_file"]).resolve()
    scan_corner = str(target_info["scan_corner"]).strip()
    if not mos_targets:
        return {
            "ok": False,
            "value": None,
            "details": [],
            "reason": f"No MOS include target found for corner {corner_name}.",
        }

    corner_params_raw, corner_param_contexts = _collect_param_assignments_from_section(
        scan_file, scan_corner, lines_cache, section_cache
    )
    if scan_file != root_file:
        wrapper_params_raw, wrapper_param_contexts = _collect_param_assignments_from_section(
            root_file, corner_name, lines_cache, section_cache
        )
        corner_params_raw.update(wrapper_params_raw)
        corner_param_contexts.update(wrapper_param_contexts)

    def _collect_for_mode(scan_mode):
        mode_entries = []
        mode_seen = set()
        for target_file, target_section in mos_targets:
            target_params_raw, target_param_contexts = _collect_param_assignments_from_section(
                target_file, target_section, lines_cache, section_cache
            )
            merged_raw = dict(corner_params_raw)
            merged_raw.update(target_params_raw)
            merged_contexts = dict(corner_param_contexts)
            merged_contexts.update(target_param_contexts)
            symbols, _pending, _param_errors = _resolve_param_assignments(
                merged_raw,
                allow_unknown_as_zero=False,
                unknown_warnings_map=None,
                contexts=merged_contexts,
            )
            result = _extract_tox_entries_from_section(
                target_file,
                target_section,
                device_root,
                polarity,
                lines_cache,
                section_cache,
                symbols,
                scan_mode=scan_mode,
            )
            if not result["ok"]:
                return result
            for item in result["entries"]:
                model_key = (
                    item["file"],
                    item["section"],
                    item["model"],
                    item.get("scope", ""),
                    item.get("subckt", ""),
                    item.get("source_field", ""),
                    item.get("source_expr", ""),
                )
                if model_key in mode_seen:
                    continue
                mode_seen.add(model_key)
                mode_entries.append(item)
        return {"ok": True, "entries": mode_entries, "reason": ""}

    top_result = _collect_for_mode("top_only")
    if not top_result["ok"]:
        return {"ok": False, "value": None, "details": [], "reason": top_result["reason"]}
    entries = top_result["entries"]
    source = "top-level"
    if not entries:
        subckt_result = _collect_for_mode("subckt_only")
        if not subckt_result["ok"]:
            return {"ok": False, "value": None, "details": [], "reason": subckt_result["reason"]}
        entries = subckt_result["entries"]
        if entries:
            source = "subckt-fallback"

    if not entries:
        return {
            "ok": False,
            "value": None,
            "details": [],
            "reason": (
                f"No TOXE/TOX/TOXM field found for device={device_root}, "
                f"corner={corner_name}, polarity={polarity}."
            ),
        }

    numeric_entries = [item for item in entries if item.get("ok") and _is_positive_finite(item.get("value"))]
    if not numeric_entries:
        reasons = "; ".join(str(item.get("reason", "")).strip() for item in entries if item.get("reason"))
        return {
            "ok": False,
            "value": None,
            "details": entries,
            "reason": reasons or "No positive finite TOX value could be resolved.",
        }

    values = [float(item["value"]) for item in numeric_entries]
    value = float(sum(values) / len(values))
    first = dict(numeric_entries[0])
    first.update(
        {
            "ok": True,
            "value": value,
            "unit": "m",
            "device": str(device_root).strip(),
            "corner": corner_name,
            "polarity": _normalize_model_polarity(polarity),
            "source": source,
            "details": numeric_entries,
            "reason": "",
        }
    )
    if len(numeric_entries) > 1 and max(values) - min(values) > max(abs(value), 1.0) * 1e-9:
        first["status"] = f"{first.get('status', 'partial_nominal')}:averaged_multiple_models"
    return first


def _is_positive_finite(value):
    try:
        value = float(value)
    except Exception:
        return False
    return math.isfinite(value) and value > 0.0


def _first_positive_param(params, names):
    for name in names:
        key = str(name).strip().lower()
        if key in params and _is_positive_finite(params[key]):
            return key, float(params[key])
    return None, None


def _fallback_cdbpw_value(polarity, fallback_cjb0=None, fallback_lds=None):
    p = str(polarity).strip().upper()
    defaults = POLARITY_DEFAULTS.get(p, POLARITY_DEFAULTS["NMOS"])
    cjb0 = defaults["CJB0"] if fallback_cjb0 is None else float(fallback_cjb0)
    lds = defaults["LDS"] if fallback_lds is None else float(fallback_lds)
    value = float(cjb0) * float(lds)
    return value, f"fallback:CJB0*LDS ({cjb0:.3e}*{lds:.3e})"


def _compute_cdbpw_candidate(params):
    area_key, area_cap = _first_positive_param(params, ("cjd", "cj", "cjs"))
    side_key, side_cap = _first_positive_param(params, ("cjswd", "cjsw", "cjsws"))
    gate_key, gate_cap = _first_positive_param(params, ("cjswgd", "cjswg", "cjswgs"))
    xj_key, xj_val = _first_positive_param(params, ("xj",))

    parts = []
    value = 0.0
    if side_cap is not None:
        value += side_cap
        parts.append(side_key.upper())
    if gate_cap is not None:
        value += gate_cap
        parts.append(gate_key.upper())
    if area_cap is not None and xj_val is not None:
        value += area_cap * xj_val
        parts.append(f"{area_key.upper()}*{xj_key.upper()}")

    if not _is_positive_finite(value):
        return None
    return {
        "value": float(value),
        "source": "+".join(parts),
        "params": {
            "area_key": area_key,
            "sidewall_key": side_key,
            "gate_sidewall_key": gate_key,
            "xj_key": xj_key,
        },
    }


def extract_cdbpw_for_combo(
    bsim_path,
    device_root,
    corner,
    polarity,
    fallback_cjb0=None,
    fallback_lds=None,
):
    """
    Extract an equivalent drain-bulk capacitance per width for generated EKV.

    The returned `value` has units [F/m] and is intended for `c_db = W*CDBPW`.
    When adaptive BSIM candidates are missing or unsafe, the old EKV fallback
    product `CJB0*LDS` is returned with a fallback source tag.
    """
    fallback_value, fallback_source = _fallback_cdbpw_value(
        polarity,
        fallback_cjb0=fallback_cjb0,
        fallback_lds=fallback_lds,
    )

    bounds_result = extract_model_bounds_for_combo(
        bsim_path=bsim_path,
        device_root=device_root,
        corner=corner,
        polarity=polarity,
    )
    if not bounds_result.get("ok"):
        return {
            "ok": True,
            "adaptive": False,
            "value": fallback_value,
            "source": fallback_source,
            "details": [],
            "warnings": bounds_result.get("warnings", []),
            "reason": bounds_result.get("reason", "adaptive extraction unavailable"),
        }

    candidates = []
    for item in bounds_result.get("details", []) or []:
        candidate = _compute_cdbpw_candidate(item.get("params_eval", {}) or {})
        if candidate is None:
            continue
        candidate["model"] = item.get("model", "")
        candidate["section"] = item.get("section", "")
        candidate["scope"] = item.get("scope", "")
        candidates.append(candidate)

    if not candidates:
        return {
            "ok": True,
            "adaptive": False,
            "value": fallback_value,
            "source": fallback_source,
            "details": [],
            "warnings": bounds_result.get("warnings", []),
            "reason": "No finite positive BSIM junction capacitance candidate found.",
        }

    values = [item["value"] for item in candidates]
    value = float(sorted(values)[len(values) // 2])
    source_parts = sorted({item["source"] for item in candidates if item.get("source")})
    return {
        "ok": True,
        "adaptive": True,
        "value": value,
        "source": f"adaptive:{'/'.join(source_parts)}",
        "details": candidates,
        "warnings": bounds_result.get("warnings", []),
        "reason": "",
        "fallback_value": fallback_value,
    }


def extract_corner_models(file_path):
    """
    Build selectable device table by following:
    corner LIB -> MOS LIB include -> .MODEL (NMOS/PMOS).

    Returns:
    - list of dicts:
      {
        device, corner, polarity, block_type,
        normal_present, mac_subckts, normal, mac
      }
    """
    scan_mode = "both"
    root_file = Path(file_path).resolve()
    lines_cache = {}
    section_cache = {}
    root_lines = _load_lines_cached(root_file, lines_cache)
    root_sections = _parse_sections_cached(root_file, lines_cache, section_cache)

    corner_sections = []
    for sec_list in root_sections.values():
        for sec in sec_list:
            if _is_corner_lib_name(sec["name"]):
                corner_sections.append(sec)
    corner_sections.sort(key=lambda x: x["start_line"])

    combos = {}
    for corner in corner_sections:
        c_name = corner["name"]
        start = max(corner["start_line"], 1)
        end = min(corner["end_line"], len(root_lines))

        for lineno in range(start, end + 1):
            include = _parse_lib_include(root_lines[lineno - 1])
            if not include:
                continue

            mos_section = include["section"]
            if not _is_mos_lib_candidate(mos_section):
                continue

            target_file = _resolve_include_file(root_file, include["file"])
            model_map = _scan_models_from_section(
                target_file,
                mos_section,
                lines_cache,
                section_cache,
                scan_mode=scan_mode,
            )
            for info in model_map.values():
                root = info["device"]
                polarity = info["polarity"]
                key = (root.upper(), c_name.upper(), polarity)
                hit = combos.get(key)
                if hit is None:
                    hit = {
                        "device": root,
                        "corner": c_name,
                        "polarity": polarity,
                        "block_type": "RF" if _is_rf_pair(root, c_name) else "STD",
                        "normal_present": False,
                        "mac_subckts": set(),
                    }
                    combos[key] = hit
                if info.get("normal_present"):
                    hit["normal_present"] = True
                hit["mac_subckts"].update(info.get("mac_subckts", set()))

    ordered = sorted(
        combos.values(),
        key=lambda x: (str(x["corner"]).upper(), str(x["device"]).upper(), str(x["polarity"]).upper()),
    )

    out = []
    for item in ordered:
        mac_subckts = sorted(item["mac_subckts"], key=lambda x: str(x).upper())
        definition_source = _definition_source_label(bool(item["normal_present"]), mac_subckts)
        out.append(
            {
                "device": item["device"],
                "corner": item["corner"],
                "polarity": item["polarity"],
                "block_type": item["block_type"],
                "normal_present": bool(item["normal_present"]),
                "mac_subckts": mac_subckts,
                "normal": "Y" if item["normal_present"] else "-",
                "mac": "/".join(mac_subckts) if mac_subckts else "-",
                "definition_source": definition_source,
            }
        )
    return out


def get_available_mos_entries(input_spec):
    """
    Resolve BSIM input and return available selectable entries.

    Returns:
    - dict with keys:
      - bsim_path: resolved Path
      - entries: list[{device, corner, polarity, block_type}]
    """
    bsim_path = resolve_bsim_reading_path(input_spec)
    entries = extract_corner_models(bsim_path)
    return {"bsim_path": bsim_path, "entries": entries}


def _spice_path(path_like):
    return str(Path(path_like)).replace("\\", "/")


def _spice_file_reference(path_like, cwd=None, prefer_relative=True):
    return spice_path_reference(
        path_like,
        cwd=cwd,
        prefer_relative=prefer_relative,
    )


def _normalize_param_name(name):
    text = str(name).strip().strip("{}").strip()
    if not text:
        return ""
    return text.lower()


def parse_undefined_parameters(log_text):
    seen = set()
    ordered = []
    for match in UNDEFINED_PARAM_PATTERN.finditer(str(log_text)):
        name = _normalize_param_name(match.group(1))
        if not name or name in seen:
            continue
        seen.add(name)
        ordered.append(name)
    return ordered


def get_solution_wrapper_lib_path(bsim_path):
    path = Path(bsim_path).resolve()
    parts = {part.lower() for part in path.parts}
    if ".parser_cache" in parts:
        manifest_candidates = sorted(path.parents[0].glob("parser_preprocess_manifest.json"))
        if manifest_candidates:
            try:
                manifest = json.loads(manifest_candidates[0].read_text(encoding="utf-8"))
                raw_path = manifest.get("raw_path") or manifest.get("package_source_path")
                if raw_path:
                    return wrapper_lib_path_for_bsim(raw_path)
            except Exception:
                pass
        package_dir = WRAPPER_LIB_DIR
    else:
        return wrapper_lib_path_for_bsim(path)
    return package_dir.joinpath(f"{path.stem}_wrapper.l")


def _normalize_corners(corners):
    ordered = []
    seen = set()
    for corner in corners or []:
        name = str(corner).strip()
        if not name:
            continue
        upper = name.upper()
        if upper in seen:
            continue
        seen.add(upper)
        ordered.append(name)
    ordered.sort(key=_corner_sort_key)
    return ordered


def _parse_param_settings_block(lines):
    begin_idx = None
    end_idx = None
    begin_mark = PARAM_SETTINGS_BEGIN_MARK.upper()
    end_mark = PARAM_SETTINGS_END_MARK.upper()
    for idx, raw in enumerate(lines):
        stripped = str(raw).strip()
        upper = stripped.upper()
        if upper == begin_mark:
            begin_idx = idx
            end_idx = None
            continue
        if begin_idx is not None and upper == end_mark:
            end_idx = idx
            break

    if begin_idx is None or end_idx is None or end_idx <= begin_idx:
        return {}, False

    params = {}
    for raw in lines[begin_idx + 1 : end_idx]:
        line = _strip_inline_comment(raw).strip()
        if not line or line.startswith("*"):
            continue
        parsed = _parse_assignments_from_lines([line])
        for key, value in parsed.items():
            norm = _normalize_param_name(key)
            if not norm:
                continue
            params[norm] = str(value).strip()
    return params, True


def _parse_all_param_assignments(lines):
    params = {}
    idx = 0
    total = len(lines)
    while idx < total:
        raw = lines[idx]
        stripped = raw.lstrip()
        if not stripped or stripped.startswith("*"):
            idx += 1
            continue
        if not stripped.lower().startswith(".param"):
            idx += 1
            continue
        block = [raw]
        idx += 1
        while idx < total and lines[idx].lstrip().startswith("+"):
            block.append(lines[idx])
            idx += 1
        parsed = _parse_assignments_from_lines(block)
        for key, value in parsed.items():
            norm = _normalize_param_name(key)
            if not norm:
                continue
            params[norm] = str(value).strip()
    return params


def _parse_wrapper_corner_param_map(lines):
    sections = _parse_lib_sections(lines)
    corner_param_map = {}
    for records in sections.values():
        for sec in records:
            corner_name = str(sec.get("name", "")).strip()
            if not corner_name:
                continue
            corner_key = corner_name.upper()
            start = max(int(sec.get("start_line", 1)), 1)
            end = max(int(sec.get("end_line", start)), start)
            params = corner_param_map.setdefault(corner_key, {})
            lineno = start + 1
            while lineno < end:
                raw = lines[lineno - 1]
                stripped = raw.lstrip()
                if stripped.lower().startswith(".param"):
                    block = [raw]
                    lineno += 1
                    while lineno < end and lines[lineno - 1].lstrip().startswith("+"):
                        block.append(lines[lineno - 1])
                        lineno += 1
                    parsed = _parse_assignments_from_lines(block)
                    for key, value in parsed.items():
                        norm = _normalize_param_name(key)
                        if not norm:
                            continue
                        params[norm] = str(value).strip()
                    continue
                lineno += 1
    return corner_param_map


def _normalize_param_map(param_map, default_value="1e-9"):
    normalized = {}
    for raw_key, raw_value in dict(param_map or {}).items():
        key = _normalize_param_name(raw_key)
        if not key:
            continue
        value = str(raw_value).strip() if raw_value is not None else ""
        normalized[key] = value or str(default_value)
    return normalized


def _normalize_corner_param_map(corner_param_map, global_param_map, default_value="1e-9"):
    normalized = {}
    source = corner_param_map or {}
    if not isinstance(source, dict):
        return normalized
    global_map = dict(global_param_map or {})
    for raw_corner, raw_params in source.items():
        corner_name = str(raw_corner).strip()
        if not corner_name:
            continue
        corner_key = corner_name.upper()
        bucket = normalized.setdefault(corner_key, {})

        if isinstance(raw_params, dict):
            iterable = raw_params.items()
        elif isinstance(raw_params, (list, tuple, set)):
            iterable = [(name, global_map.get(_normalize_param_name(name), default_value)) for name in raw_params]
        else:
            continue

        for raw_key, raw_value in iterable:
            key = _normalize_param_name(raw_key)
            if not key:
                continue
            value = str(raw_value).strip() if raw_value is not None else ""
            if not value:
                value = str(global_map.get(key, default_value)).strip() or str(default_value)
            bucket[key] = value
    return normalized


def read_solution_wrapper_state(path_like):
    path = Path(path_like)
    state = {
        "global_param_map": {},
        "corner_param_map": {},
        "has_settings_block": False,
    }
    if not path.exists():
        return state

    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    global_params, has_settings_block = _parse_param_settings_block(lines)
    corner_param_map = _parse_wrapper_corner_param_map(lines)

    if has_settings_block:
        normalized_global = _normalize_param_map(global_params)
    else:
        normalized_global = _normalize_param_map(_parse_all_param_assignments(lines))

    normalized_corner = _normalize_corner_param_map(corner_param_map, normalized_global)
    if normalized_corner:
        for corner_params in normalized_corner.values():
            for key, value in corner_params.items():
                if key not in normalized_global:
                    normalized_global[key] = str(value).strip() or "1e-9"

    state["global_param_map"] = normalized_global
    state["corner_param_map"] = normalized_corner
    state["has_settings_block"] = bool(has_settings_block)
    return state


def hash_bsim_file(path_like):
    path = Path(path_like)
    if not path.exists() or (not path.is_file()):
        return ""
    import hashlib

    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def read_solution_param_map(path_like):
    state = read_solution_wrapper_state(path_like)
    return dict(state.get("global_param_map", {}))


def hash_solution_param_file(path_like):
    path = Path(path_like)
    if not path.exists():
        return ""
    param_map = read_solution_param_map(path)
    if not param_map:
        return ""
    payload = "\n".join(
        f"{k}={str(param_map[k]).strip()}" for k in sorted(param_map.keys(), key=lambda x: x.lower())
    ).encode("utf-8")
    import hashlib

    return hashlib.sha256(payload).hexdigest()


def _find_marked_block_bounds(lines, begin_mark, end_mark):
    begin_idx = None
    end_idx = None
    begin_upper = str(begin_mark).strip().upper()
    end_upper = str(end_mark).strip().upper()
    for idx, raw in enumerate(lines):
        upper = str(raw).strip().upper()
        if upper == begin_upper:
            begin_idx = idx
            end_idx = None
            continue
        if begin_idx is not None and upper == end_upper:
            end_idx = idx
            break
    if begin_idx is None or end_idx is None or end_idx <= begin_idx:
        return None
    return begin_idx, end_idx


def _format_manifest_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value).strip()


def _format_manifest_list(values):
    items = [str(value).strip() for value in (values or []) if str(value).strip()]
    return "; ".join(items) if items else "-"


def _render_wrapper_manifest_block_lines(
    bsim_path,
    wrapper_path,
    parser_result=None,
):
    bsim = Path(bsim_path).resolve()
    wrapper = Path(wrapper_path).resolve()
    rel_bsim = _spice_file_reference(bsim, cwd=wrapper.parent)
    payload = {
        "manifest_version": WRAPPER_MANIFEST_VERSION,
        "base_bsim": rel_bsim,
        "base_bsim_hash": hash_bsim_file(bsim),
    }
    lines = [WRAPPER_MANIFEST_BEGIN_MARK]
    for key in (
        "manifest_version",
        "base_bsim",
        "base_bsim_hash",
    ):
        lines.append(f"* {key}: {_format_manifest_value(payload[key])}")
    summary = dict(parser_result or {})
    if summary:
        lines.append("* parser_result:")
        lines.append(f"*   discovered_entries: {int(summary.get('discovered_entries', 0) or 0)}")
        lines.append(
            f"*   wrapper_supported_entries: {int(summary.get('wrapper_supported_entries', 0) or 0)}"
        )
        lines.append(f"*   skipped_entries: {int(summary.get('skipped_entries', 0) or 0)}")
        skipped_by_reason = dict(summary.get("skipped_by_reason", {}) or {})
        if skipped_by_reason:
            lines.append("*   skipped_reasons:")
            for reason in sorted(skipped_by_reason.keys()):
                lines.append(f"*     {reason}: {_format_manifest_list(skipped_by_reason[reason])}")
    lines.append(WRAPPER_MANIFEST_END_MARK)
    return lines


def _combo_label_for_manifest(item):
    if isinstance(item, dict):
        combo = str(item.get("combo", "")).strip()
        if combo:
            return combo
        device = str(item.get("device", "")).strip()
        corner = str(item.get("corner", "")).strip()
        polarity = str(item.get("polarity", "")).strip().upper()
        if device or corner or polarity:
            return f"{device}/{corner}/{polarity}"
    return str(item).strip()


def _build_parser_result_summary(report):
    combo_results = list(dict(report or {}).get("combo_results", []) or [])
    skipped = [item for item in combo_results if bool(item.get("skipped"))]
    supported = [item for item in combo_results if item.get("ok")]
    skipped_by_reason = {}
    for item in skipped:
        reason = str(item.get("skip_reason") or item.get("reason") or "probe_failed").strip()
        reason = reason or "probe_failed"
        skipped_by_reason.setdefault(reason, []).append(_combo_label_for_manifest(item))
    return {
        "discovered_entries": int(dict(report or {}).get("discovered_entry_count", len(combo_results)) or 0),
        "wrapper_supported_entries": len(supported),
        "skipped_entries": len(skipped),
        "skipped_by_reason": skipped_by_reason,
    }


def update_solution_wrapper_parser_result(
    bsim_path,
    wrapper_path,
    parser_result=None,
):
    wrapper = Path(wrapper_path).resolve()
    if not wrapper.exists():
        return False
    lines = wrapper.read_text(encoding="utf-8", errors="ignore").splitlines()
    manifest_block = _render_wrapper_manifest_block_lines(
        bsim_path=bsim_path,
        wrapper_path=wrapper,
        parser_result=parser_result,
    )
    manifest_bounds = _find_marked_block_bounds(
        lines,
        WRAPPER_MANIFEST_BEGIN_MARK,
        WRAPPER_MANIFEST_END_MARK,
    )
    if manifest_bounds is None:
        insert_idx = 0
        while insert_idx < len(lines):
            stripped = str(lines[insert_idx]).strip()
            if stripped.startswith("*") or not stripped:
                insert_idx += 1
                continue
            break
        lines[insert_idx:insert_idx] = manifest_block + [""]
    else:
        begin_idx, end_idx = manifest_bounds
        lines[begin_idx : end_idx + 1] = manifest_block
    wrapper.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return True


def read_solution_wrapper_manifest(path_like):
    path = Path(path_like)
    manifest = {
        "manifest_version": "",
        "base_bsim": "",
        "base_bsim_hash": "",
        "has_manifest_block": False,
    }
    if not path.exists():
        return manifest

    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    bounds = _find_marked_block_bounds(lines, WRAPPER_MANIFEST_BEGIN_MARK, WRAPPER_MANIFEST_END_MARK)
    if bounds is None:
        return manifest

    begin_idx, end_idx = bounds
    for raw in lines[begin_idx + 1 : end_idx]:
        text = str(raw).strip()
        if not text.startswith("*"):
            continue
        payload = text.lstrip("*").strip()
        if ":" not in payload:
            continue
        key, value = payload.split(":", 1)
        norm_key = str(key).strip().lower()
        norm_value = str(value).strip()
        if norm_key == "manifest_version":
            manifest["manifest_version"] = norm_value
        elif norm_key == "base_bsim":
            manifest["base_bsim"] = norm_value
        elif norm_key == "base_bsim_hash":
            manifest["base_bsim_hash"] = norm_value
    manifest["has_manifest_block"] = True
    return manifest


def _normalize_combo_manifest_key(corner, polarity, device):
    corner_text = str(corner).strip().upper()
    pair = _normalize_combo_marker_pair(polarity, device)
    if not corner_text or pair is None:
        return None
    pol_text, dev_text = pair
    return corner_text, pol_text, dev_text


def _requested_combo_manifest_keys(combos):
    keys = set()
    for item in combos or []:
        key = _normalize_combo_manifest_key(
            item.get("corner", ""),
            item.get("polarity", ""),
            item.get("device", ""),
        )
        if key is not None:
            keys.add(key)
    return keys


def _marker_combo_manifest_keys(marker_pair_map):
    keys = set()
    for corner_upper, pairs in dict(marker_pair_map or {}).items():
        corner_text = str(corner_upper).strip().upper()
        if not corner_text:
            continue
        for pair in pairs or set():
            if not pair:
                continue
            pol_text, dev_text = pair
            keys.add((corner_text, str(pol_text).strip().upper(), str(dev_text).strip().lower()))
    return keys


def _resolve_manifest_base_bsim_path(wrapper_path, manifest_base_bsim):
    wrapper = Path(wrapper_path).resolve()
    token = str(manifest_base_bsim or "").strip().strip('"').strip("'")
    if not token:
        return None
    path = user_path(token)
    if path.is_absolute():
        return path.resolve()
    return wrapper.parent.joinpath(path).resolve()


def evaluate_wrapper_manifest_compatibility(
    bsim_path,
    wrapper_path=None,
):
    bsim = Path(bsim_path).resolve()
    wrapper = Path(wrapper_path or get_solution_wrapper_lib_path(bsim)).resolve()
    result = {
        "ok": False,
        "wrapper_path": wrapper,
        "reason": "",
        "manifest": {},
    }
    if not wrapper.exists():
        result["reason"] = "Wrapper file not found."
        return result

    manifest = read_solution_wrapper_manifest(wrapper)
    result["manifest"] = dict(manifest)
    if not manifest.get("has_manifest_block"):
        result["reason"] = "Wrapper manifest block not found."
        return result
    if str(manifest.get("manifest_version", "")).strip() != WRAPPER_MANIFEST_VERSION:
        result["reason"] = "Wrapper manifest version mismatch."
        return result

    manifest_base = _resolve_manifest_base_bsim_path(wrapper, manifest.get("base_bsim", ""))
    if manifest_base is None or manifest_base != bsim:
        result["reason"] = "Wrapper base BSIM path mismatch."
        return result

    current_hash = hash_bsim_file(bsim)
    if not current_hash or current_hash != str(manifest.get("base_bsim_hash", "")).strip():
        result["reason"] = "Wrapper base BSIM hash mismatch."
        return result

    result["ok"] = True
    result["reason"] = "Wrapper manifest matches current BSIM input."
    return result


def can_skip_wrapper_parse_probe(
    bsim_path,
    combos,
    wrapper_path=None,
):
    bsim = Path(bsim_path).resolve()
    wrapper = Path(wrapper_path or get_solution_wrapper_lib_path(bsim)).resolve()
    result = {
        "ok": False,
        "wrapper_path": wrapper,
        "reason": "",
        "requested_combo_count": 0,
        "recorded_combo_count": 0,
    }
    manifest_check = evaluate_wrapper_manifest_compatibility(
        bsim_path=bsim,
        wrapper_path=wrapper,
    )
    if not manifest_check.get("ok"):
        result["reason"] = manifest_check.get("reason", "")
        return result

    lines = wrapper.read_text(encoding="utf-8", errors="ignore").splitlines()
    marker_pair_map = _extract_wrapper_combo_marker_map(lines)
    requested_keys = _requested_combo_manifest_keys(combos)
    recorded_keys = _marker_combo_manifest_keys(marker_pair_map)
    result["requested_combo_count"] = len(requested_keys)
    result["recorded_combo_count"] = len(recorded_keys)
    if not requested_keys:
        result["reason"] = "No requested combos were provided."
        return result
    if not requested_keys.issubset(recorded_keys):
        result["reason"] = "Requested combos are not covered by wrapper markers."
        return result

    result["ok"] = True
    result["reason"] = "Wrapper manifest and combo markers cover requested combos."
    return result


def write_solution_wrapper_lib(
    bsim_path,
    corners,
    param_map=None,
    corner_param_map=None,
    wrapper_path=None,
):
    bsim = Path(bsim_path).resolve()
    wrapper = Path(wrapper_path or get_solution_wrapper_lib_path(bsim)).resolve()
    wrapper.parent.mkdir(parents=True, exist_ok=True)

    normalized_params = _normalize_param_map(param_map, default_value="1e-9")
    normalized_corner_params = _normalize_corner_param_map(
        corner_param_map,
        normalized_params,
        default_value="1e-9",
    )
    if normalized_corner_params:
        for corner_params in normalized_corner_params.values():
            for key, value in corner_params.items():
                if key not in normalized_params:
                    normalized_params[key] = str(value).strip() or "1e-9"

    normalized_corners = _normalize_corners(
        list(corners or []) + list(normalized_corner_params.keys())
    )

    rel_bsim = _spice_file_reference(bsim, cwd=wrapper.parent)
    lines = [
        "* Auto-generated BSIM wrapper for unresolved parameter solution.",
        f"* Base BSIM: {bsim.name}",
        f"* Param count: {len(normalized_params)}",
        "",
    ]
    lines.extend(
        _render_wrapper_manifest_block_lines(
            bsim_path=bsim,
            wrapper_path=wrapper,
        )
    )
    lines.append("")
    param_lines = []
    for key in sorted(normalized_params.keys(), key=lambda x: x.lower()):
        value = normalized_params[key]
        param_lines.append(f".param {key}={value}")

    lines.append(PARAM_SETTINGS_BEGIN_MARK)
    if param_lines:
        lines.extend(param_lines)
    lines.append(PARAM_SETTINGS_END_MARK)
    lines.append("")

    for corner in normalized_corners:
        lines.append(f".LIB {corner}")
        if corner_param_map is None:
            section_param_lines = list(param_lines)
        else:
            section_param_lines = []
            section_params = normalized_corner_params.get(str(corner).upper(), {})
            for key in sorted(section_params.keys(), key=lambda x: x.lower()):
                value = section_params.get(key, "")
                if not value:
                    value = normalized_params.get(key, "1e-9")
                section_param_lines.append(f".param {key}={value}")
        if section_param_lines:
            lines.extend(section_param_lines)
        lines.extend(
            [
                f'.lib "{rel_bsim}" {corner}',
                f".ENDL {corner}",
                "",
            ]
        )
    wrapper.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return wrapper


def _normalize_combo_marker_pair(polarity, device):
    pol = str(polarity).strip().upper()
    dev = str(device).strip().lower()
    if not pol or not dev:
        return None
    return pol, dev


def _parse_wrapper_combo_marker_line(line):
    match = WRAPPER_COMBO_MARKER_PATTERN.match(str(line).strip())
    if not match:
        return None
    corner = str(match.group(1) or "").strip()
    if not corner:
        return None
    corner_upper = corner.upper()
    pairs = []
    payload = str(match.group(2) or "").strip()
    if payload:
        for chunk in payload.split(";"):
            token = str(chunk).strip().strip("()")
            if not token:
                continue
            if "," not in token:
                continue
            pol_text, dev_text = token.split(",", 1)
            pair = _normalize_combo_marker_pair(pol_text, dev_text)
            if pair is None:
                continue
            pairs.append(pair)
    return {"corner": corner, "corner_upper": corner_upper, "pairs": pairs}


def _extract_wrapper_combo_marker_map(lines):
    marker_map = {}
    for raw in lines or []:
        parsed = _parse_wrapper_combo_marker_line(raw)
        if not parsed:
            continue
        corner_upper = parsed["corner_upper"]
        bucket = marker_map.setdefault(corner_upper, set())
        for pair in parsed.get("pairs", []):
            bucket.add(pair)
    return marker_map


def _format_wrapper_combo_marker_line(corner, pairs):
    corner_name = str(corner).strip()
    entries = sorted({p for p in (pairs or []) if p}, key=lambda x: (x[0], x[1]))
    payload = "; ".join(f"{pol},{dev}" for pol, dev in entries)
    return (
        f"{WRAPPER_COMBO_MARKER_PREFIX} corner={corner_name}, "
        f"(polarity, device)=({payload})"
    )


def _find_param_settings_bounds(lines):
    return _find_marked_block_bounds(lines, PARAM_SETTINGS_BEGIN_MARK, PARAM_SETTINGS_END_MARK)


def _render_param_settings_block_lines(param_map):
    normalized = dict(param_map or {})
    block = [PARAM_SETTINGS_BEGIN_MARK]
    for key in sorted(normalized.keys(), key=lambda x: x.lower()):
        value = str(normalized.get(key, "1e-9")).strip() or "1e-9"
        block.append(f".param {key}={value}")
    block.append(PARAM_SETTINGS_END_MARK)
    return block


def _render_wrapper_corner_section_lines(corner, section_params, global_params, rel_bsim):
    lines = [f".LIB {corner}"]
    params = dict(section_params or {})
    for key in sorted(params.keys(), key=lambda x: x.lower()):
        value = str(params.get(key, "")).strip()
        if not value:
            value = str(dict(global_params or {}).get(key, "1e-9")).strip() or "1e-9"
        lines.append(f".param {key}={value}")
    lines.append(f'.lib "{rel_bsim}" {corner}')
    lines.append(f".ENDL {corner}")
    return lines


def _build_default_wrapper_lines(bsim_path, wrapper_path, param_count):
    return [
        "* Auto-generated BSIM wrapper for unresolved parameter solution.",
        f"* Base BSIM: {Path(bsim_path).name}",
        f"* Param count: {int(param_count)}",
        "",
    ] + _render_wrapper_manifest_block_lines(
        bsim_path=bsim_path,
        wrapper_path=wrapper_path,
    ) + [""]


def _upsert_wrapper_corner_incremental(
    bsim_path,
    wrapper_path,
    corner,
    param_map,
    corner_param_map,
    marker_pair_map=None,
    reset_file=False,
    clear_all_marker_lines=False,
):
    bsim = Path(bsim_path).resolve()
    wrapper = Path(wrapper_path).resolve()
    wrapper.parent.mkdir(parents=True, exist_ok=True)

    normalized_params = _normalize_param_map(param_map, default_value="1e-9")
    normalized_corner_params = _normalize_corner_param_map(
        corner_param_map,
        normalized_params,
        default_value="1e-9",
    )
    for corner_params in normalized_corner_params.values():
        for key, value in corner_params.items():
            if key not in normalized_params:
                normalized_params[key] = str(value).strip() or "1e-9"

    corner_name = str(corner).strip()
    if not corner_name:
        raise ValueError("corner must not be empty.")
    corner_upper = corner_name.upper()
    normalized_corner_params.setdefault(corner_upper, {})
    rel_bsim = _spice_file_reference(bsim, cwd=wrapper.parent)

    if wrapper.exists() and not reset_file:
        old_text = wrapper.read_text(encoding="utf-8", errors="ignore")
        lines = old_text.splitlines()
    else:
        old_text = ""
        lines = _build_default_wrapper_lines(
            bsim_path=bsim,
            wrapper_path=wrapper,
            param_count=len(normalized_params),
        )

    if not lines:
        lines = _build_default_wrapper_lines(
            bsim_path=bsim,
            wrapper_path=wrapper,
            param_count=len(normalized_params),
        )

    # Keep metadata header in sync when present.
    for idx, raw in enumerate(lines):
        stripped = str(raw).strip()
        upper = stripped.upper()
        if upper.startswith(WRAPPER_BASE_LINE_PREFIX.upper()):
            lines[idx] = f"* Base BSIM: {bsim.name}"
        elif upper.startswith("* PARAM COUNT:"):
            lines[idx] = f"* Param count: {len(normalized_params)}"

    manifest_block = _render_wrapper_manifest_block_lines(
        bsim_path=bsim,
        wrapper_path=wrapper,
    )
    manifest_bounds = _find_marked_block_bounds(
        lines,
        WRAPPER_MANIFEST_BEGIN_MARK,
        WRAPPER_MANIFEST_END_MARK,
    )
    if manifest_bounds is None:
        insert_idx = 0
        while insert_idx < len(lines):
            stripped = str(lines[insert_idx]).strip()
            if stripped.startswith("*") or not stripped:
                insert_idx += 1
                continue
            break
        lines[insert_idx:insert_idx] = manifest_block + [""]
    else:
        begin_idx, end_idx = manifest_bounds
        lines[begin_idx : end_idx + 1] = manifest_block

    settings_block = _render_param_settings_block_lines(normalized_params)
    settings_bounds = _find_param_settings_bounds(lines)
    if settings_bounds is None:
        insert_idx = 0
        while insert_idx < len(lines):
            stripped = str(lines[insert_idx]).strip()
            if stripped.startswith("*") or not stripped:
                insert_idx += 1
                continue
            break
        lines[insert_idx:insert_idx] = settings_block + [""]
    else:
        begin_idx, end_idx = settings_bounds
        lines[begin_idx : end_idx + 1] = settings_block

    section_lines = _render_wrapper_corner_section_lines(
        corner=corner_name,
        section_params=normalized_corner_params.get(corner_upper, {}),
        global_params=normalized_params,
        rel_bsim=rel_bsim,
    )
    sections = _parse_lib_sections(lines)
    records = sorted(sections.get(corner_upper, []), key=lambda x: int(x.get("start_line", 0)))
    if records:
        first = records[0]
        start = max(int(first.get("start_line", 1)) - 1, 0)
        end = max(int(first.get("end_line", start + 1)), start + 1)
        lines[start:end] = section_lines
    else:
        if lines and str(lines[-1]).strip():
            lines.append("")
        lines.extend(section_lines)

    # Refresh target corner marker line and keep others untouched.
    filtered_lines = []
    for raw in lines:
        parsed = _parse_wrapper_combo_marker_line(raw)
        if parsed:
            if bool(clear_all_marker_lines):
                continue
            if parsed.get("corner_upper", "") == corner_upper:
                continue
        filtered_lines.append(raw)
    lines = filtered_lines

    marker_pairs = set()
    if isinstance(marker_pair_map, dict):
        marker_pairs = set(marker_pair_map.get(corner_upper, set()) or set())
    if marker_pairs:
        marker_line = _format_wrapper_combo_marker_line(corner_name, marker_pairs)
        sections = _parse_lib_sections(lines)
        records = sorted(sections.get(corner_upper, []), key=lambda x: int(x.get("start_line", 0)))
        if records:
            start = max(int(records[0].get("start_line", 1)) - 1, 0)
            lines[start:start] = [marker_line]

    new_text = "\n".join(lines).rstrip() + "\n"
    changed = new_text != old_text
    if changed:
        wrapper.write_text(new_text, encoding="utf-8")
    return {
        "wrapper_path": wrapper,
        "changed": changed,
        "param_map": normalized_params,
        "corner_param_map": normalized_corner_params,
    }


def _prune_unmarked_wrapper_sections(wrapper_path, marker_pair_map, candidate_corners=None):
    wrapper = Path(wrapper_path).resolve()
    if not wrapper.exists():
        return False
    if candidate_corners is not None and not list(candidate_corners):
        return False
    keep_corners = {
        str(corner).strip().upper()
        for corner, pairs in dict(marker_pair_map or {}).items()
        if str(corner).strip() and bool(pairs)
    }
    candidate_corner_set = {
        str(corner).strip().upper()
        for corner in (candidate_corners or [])
        if str(corner).strip()
    }
    lines = wrapper.read_text(encoding="utf-8", errors="ignore").splitlines()
    sections = _parse_lib_sections(lines)
    removals = []
    for corner_upper, records in sections.items():
        corner_key = str(corner_upper).strip().upper()
        if candidate_corner_set and corner_key not in candidate_corner_set:
            continue
        if corner_key in keep_corners:
            continue
        for record in records:
            start = max(int(record.get("start_line", 1)) - 1, 0)
            end = max(int(record.get("end_line", start + 1)), start + 1)
            if start > 0:
                parsed = _parse_wrapper_combo_marker_line(lines[start - 1])
                if parsed and parsed.get("corner_upper", "") == str(corner_upper).strip().upper():
                    start -= 1
            removals.append((start, min(end, len(lines))))
    if not removals:
        return False
    for start, end in sorted(removals, reverse=True):
        del lines[start:end]
        while start < len(lines) and start > 0 and not str(lines[start]).strip() and not str(lines[start - 1]).strip():
            del lines[start]
    wrapper.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return True


def _format_probe_number(value):
    return f"{float(value):.12g}"


def _dedupe_preserve_order(values):
    out = []
    seen = set()
    for item in values:
        token = str(item).strip()
        if not token:
            continue
        key = token.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(token)
    return out


def _get_default_probe_geometry():
    w = NGSPICE_OP_CFG.get("probe_default_w", 5e-6)
    l = NGSPICE_OP_CFG.get("probe_default_l", 1.5e-6)
    try:
        w = float(w)
        l = float(l)
    except Exception:
        return {
            "ok": False,
            "reason": f"Invalid fixed probe geometry config (W={w}, L={l}).",
        }
    if not (math.isfinite(w) and math.isfinite(l)) or w <= 0 or l <= 0:
        return {
            "ok": False,
            "reason": f"Invalid fixed probe geometry config (W={w}, L={l}).",
        }
    if not (w >= l):
        return {
            "ok": False,
            "reason": f"Fixed probe geometry must satisfy W>=L (W={w}, L={l}).",
        }
    return {
        "ok": True,
        "w": w,
        "l": l,
        "source": "fixed-default",
    }


def _select_adaptive_probe_geometry(
    bsim_lib_path,
    corner_name,
    model_name,
    polarity,
):
    adaptive = extract_model_bounds_for_combo(
        bsim_path=bsim_lib_path,
        device_root=model_name,
        corner=corner_name,
        polarity=polarity,
    )
    if not adaptive.get("ok"):
        return {
            "ok": False,
            "reason": adaptive.get("reason", "adaptive geometry unavailable"),
        }
    bounds = adaptive.get("bounds", {})
    try:
        lmin = float(bounds["lmin"])
        lmax = float(bounds["lmax"])
        wmin = float(bounds["wmin"])
        wmax = float(bounds["wmax"])
    except Exception:
        return {
            "ok": False,
            "reason": "Adaptive bounds missing or non-numeric.",
        }
    if (
        not all(math.isfinite(x) for x in [lmin, lmax, wmin, wmax])
        or lmin <= 0
        or lmax <= 0
        or wmin <= 0
        or wmax <= 0
        or lmax < lmin
        or wmax < wmin
    ):
        return {
            "ok": False,
            "reason": (
                "Invalid adaptive bounds: "
                f"L=[{lmin}, {lmax}], W=[{wmin}, {wmax}]"
            ),
        }

    probe_l = math.sqrt(lmin * lmax)
    probe_w = math.sqrt(wmin * wmax)
    source = "adaptive-log-midpoint"
    if not (probe_w > probe_l):
        adjusted_w = min(max(probe_l * 1.01, wmin), wmax)
        if adjusted_w > probe_l:
            probe_w = adjusted_w
            source = "adaptive-adjusted-w"
        else:
            return {
                "ok": False,
                "reason": (
                    "Adaptive bounds cannot satisfy W>L: "
                    f"L=[{lmin}, {lmax}], W=[{wmin}, {wmax}]"
                ),
            }

    return {
        "ok": True,
        "w": probe_w,
        "l": probe_l,
        "source": source,
    }


def _run_single_probe_attempt(
    exe_path,
    bsim_file,
    corner_name,
    model_name,
    bias_lines,
    probe_w,
    probe_l,
    source_tag,
):
    bsim_dir = Path(bsim_file).resolve().parent
    geom_line = (
        f"[PROBE_GEOM] source={source_tag} "
        f"W={_format_probe_number(probe_w)} L={_format_probe_number(probe_l)}"
    )

    try:
        with tempfile.TemporaryDirectory(prefix="auto_bsim_probe_") as tmp:
            tmp_dir = Path(tmp)
            lib_text = _spice_file_reference(bsim_file, cwd=bsim_dir)
            netlist_lines = [
                ".title auto_bsim_parser_probe",
                f'.lib "{lib_text}" {corner_name}',
                f".param W={_format_probe_number(probe_w)} L={_format_probe_number(probe_l)}",
                *bias_lines,
                f"M1 d g s b {model_name} W={{W}} L={{L}}",
                ".op",
                ".end",
            ]
            netlist_file = tmp_dir.joinpath("probe.cir")
            log_file = tmp_dir.joinpath("probe.log")
            netlist_file.write_text("\n".join(netlist_lines) + "\n", encoding="utf-8")

            cmd = [exe_path, "-b", "-o", str(log_file), str(netlist_file)]
            result = subprocess.run(
                cmd,
                cwd=str(bsim_dir),
                capture_output=True,
                text=True,
                timeout=120,
            )
            log_text = ""
            if log_file.exists():
                log_text = log_file.read_text(encoding="utf-8", errors="ignore")
            output_text = "\n".join(
                part for part in [result.stdout or "", result.stderr or "", log_text] if part
            )
            undefined = parse_undefined_parameters(output_text)
            output_text = "\n".join(
                part for part in [output_text, geom_line, f"[PROBE_RC] {result.returncode}"] if part
            )
            if result.returncode == 0:
                return {
                    "ok": True,
                    "returncode": result.returncode,
                    "undefined_params": [],
                    "output": output_text,
                    "reason": "",
                    "probe_w": probe_w,
                    "probe_l": probe_l,
                    "probe_geometry_source": source_tag,
                }
            if undefined:
                return {
                    "ok": False,
                    "returncode": result.returncode,
                    "undefined_params": undefined,
                    "output": output_text,
                    "reason": "Undefined parameter detected.",
                    "probe_w": probe_w,
                    "probe_l": probe_l,
                    "probe_geometry_source": source_tag,
                }
            return {
                "ok": False,
                "returncode": result.returncode,
                "undefined_params": [],
                "output": output_text,
                "reason": "ngspice probe failed without Undefined parameter.",
                "probe_w": probe_w,
                "probe_l": probe_l,
                "probe_geometry_source": source_tag,
            }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "returncode": None,
            "undefined_params": [],
            "output": geom_line + "\n[PROBE_TIMEOUT]",
            "reason": "ngspice probe timed out.",
            "probe_w": probe_w,
            "probe_l": probe_l,
            "probe_geometry_source": source_tag,
        }
    except Exception as exc:
        return {
            "ok": False,
            "returncode": None,
            "undefined_params": [],
            "output": geom_line,
            "reason": str(exc),
            "probe_w": probe_w,
            "probe_l": probe_l,
            "probe_geometry_source": source_tag,
        }


def run_combo_parse_probe(
    bsim_lib_path,
    corner,
    device_root,
    polarity,
):
    exe_path = str(_ngspice_exe or "").strip().strip('"').strip("'")
    if not exe_path:
        return {
            "ok": False,
            "returncode": None,
            "undefined_params": [],
            "output": "",
            "reason": "ngspice executable not configured.",
        }

    corner_name = str(corner).strip()
    model_name = str(device_root).strip()
    pol = str(polarity).upper().strip()
    if not corner_name or not model_name:
        return {
            "ok": False,
            "returncode": None,
            "undefined_params": [],
            "output": "",
            "reason": "Missing corner or model name.",
        }

    if pol == "PMOS":
        bias_lines = [
            "Vd d 0 0.9",
            "Vg g 0 0.9",
            "Vs s 0 1.8",
            "Vb b 0 1.8",
        ]
    else:
        bias_lines = [
            "Vd d 0 0.9",
            "Vg g 0 0.9",
            "Vs s 0 0",
            "Vb b 0 0",
        ]

    bsim_file = Path(bsim_lib_path).resolve()
    fixed_geom = _get_default_probe_geometry()
    if not fixed_geom.get("ok"):
        return {
            "ok": False,
            "returncode": None,
            "undefined_params": [],
            "output": "",
            "reason": fixed_geom.get("reason", "Invalid fixed probe geometry."),
        }

    fixed_attempt = _run_single_probe_attempt(
        exe_path=exe_path,
        bsim_file=bsim_file,
        corner_name=corner_name,
        model_name=model_name,
        bias_lines=bias_lines,
        probe_w=fixed_geom["w"],
        probe_l=fixed_geom["l"],
        source_tag=fixed_geom["source"],
    )
    if fixed_attempt.get("ok"):
        fixed_attempt["probe_attempts"] = [fixed_geom["source"]]
        return fixed_attempt

    adaptive_geom = _select_adaptive_probe_geometry(
        bsim_lib_path=bsim_file,
        corner_name=corner_name,
        model_name=model_name,
        polarity=pol,
    )
    if adaptive_geom.get("ok"):
        adaptive_attempt = _run_single_probe_attempt(
            exe_path=exe_path,
            bsim_file=bsim_file,
            corner_name=corner_name,
            model_name=model_name,
            bias_lines=bias_lines,
            probe_w=adaptive_geom["w"],
            probe_l=adaptive_geom["l"],
            source_tag=adaptive_geom["source"],
        )
    else:
        adaptive_reason = adaptive_geom.get("reason", "adaptive geometry unavailable.")
        adaptive_attempt = {
            "ok": False,
            "returncode": None,
            "undefined_params": [],
            "output": f"[PROBE_GEOM] source=adaptive-unavailable reason={adaptive_reason}",
            "reason": f"adaptive geometry unavailable: {adaptive_reason}",
            "probe_w": None,
            "probe_l": None,
            "probe_geometry_source": "adaptive-unavailable",
        }

    combined_output = "\n".join(
        part
        for part in [
            fixed_attempt.get("output", ""),
            adaptive_attempt.get("output", ""),
        ]
        if part
    )
    undefined = _dedupe_preserve_order(
        list(fixed_attempt.get("undefined_params", []) or [])
        + list(adaptive_attempt.get("undefined_params", []) or [])
    )
    probe_attempts = [
        fixed_attempt.get("probe_geometry_source", "fixed-default"),
        adaptive_attempt.get("probe_geometry_source", "adaptive"),
    ]

    if adaptive_attempt.get("ok"):
        return {
            "ok": True,
            "returncode": adaptive_attempt.get("returncode"),
            "undefined_params": [],
            "output": combined_output,
            "reason": "",
            "probe_w": adaptive_attempt.get("probe_w"),
            "probe_l": adaptive_attempt.get("probe_l"),
            "probe_geometry_source": adaptive_attempt.get("probe_geometry_source"),
            "probe_attempts": probe_attempts,
        }

    if undefined:
        reason = "Undefined parameter detected."
    else:
        reason = "ngspice probe failed without Undefined parameter."

    return {
        "ok": False,
        "returncode": adaptive_attempt.get("returncode", fixed_attempt.get("returncode")),
        "undefined_params": undefined,
        "output": combined_output,
        "reason": reason,
        "probe_w": fixed_attempt.get("probe_w"),
        "probe_l": fixed_attempt.get("probe_l"),
        "probe_geometry_source": fixed_attempt.get("probe_geometry_source"),
        "probe_attempts": probe_attempts,
    }


def _combo_is_subckt_only(combo):
    normal_present = bool(dict(combo or {}).get("normal_present"))
    mac_subckts = dict(combo or {}).get("mac_subckts", []) or []
    mac_text = str(dict(combo or {}).get("mac", "")).strip()
    return (not normal_present) and (bool(mac_subckts) or (mac_text and mac_text != "-"))


def _classify_probe_skip_reason(combo, probe_result, undefined=None):
    undefined = list(undefined or [])
    output = str(dict(probe_result or {}).get("output", "") or "")
    reason = str(dict(probe_result or {}).get("reason", "") or "")
    lower = f"{output}\n{reason}".lower()
    if undefined:
        return "undefined_parameter"
    if _combo_is_subckt_only(combo) and "can't find model" in lower:
        return "unsupported_subckt_scope"
    if "unimplemented dot command '.lib'" in lower or "can't open include file" in lower:
        return "ngspice_lib_structure_error"
    if "adaptive geometry unavailable" in lower:
        return "adaptive_geometry_unavailable"
    return "probe_failed"


def auto_solve_undefined_parameters_for_combos(
    bsim_path,
    combos,
    wrapper_path=None,
    overwrite_wrapper=False,
    rebuild_required_set=False,
    default_value="1e-9",
    probe_fn=None,
    overwrite_txt=None,
):
    if overwrite_txt is not None:
        overwrite_wrapper = bool(overwrite_txt)
    bsim = Path(bsim_path).resolve()
    wrapper = Path(wrapper_path or get_solution_wrapper_lib_path(bsim)).resolve()
    corners = [str(c.get("corner", "")).strip() for c in combos]
    selected_corners = _normalize_corners(corners)
    if overwrite_wrapper and wrapper.exists():
        wrapper.unlink()
    manifest_check = evaluate_wrapper_manifest_compatibility(
        bsim_path=bsim,
        wrapper_path=wrapper,
    )
    marker_shortcut_enabled = bool(manifest_check.get("ok"))
    reset_old_wrapper_state = bool(wrapper.exists() and (not overwrite_wrapper) and (not marker_shortcut_enabled))
    existing_state = {"global_param_map": {}, "corner_param_map": {}}
    if not overwrite_wrapper and (not reset_old_wrapper_state):
        existing_state = read_solution_wrapper_state(wrapper)
    existing_param_map = dict(existing_state.get("global_param_map", {}))
    existing_corner_param_map = {
        str(k).upper(): dict(v)
        for k, v in dict(existing_state.get("corner_param_map", {})).items()
        if str(k).strip()
    }
    existing_params = set(existing_param_map.keys())
    existing_corner_sets = {
        str(k).upper(): set(v.keys()) for k, v in existing_corner_param_map.items()
    }
    existing_param_count = len(existing_param_map)
    param_map = dict(existing_param_map)
    corner_param_map = {
        str(k).upper(): dict(v) for k, v in existing_corner_param_map.items()
    }
    for corner_name in selected_corners:
        corner_param_map.setdefault(str(corner_name).upper(), {})

    marker_pair_map = {}
    if wrapper.exists() and (not overwrite_wrapper):
        lines = wrapper.read_text(encoding="utf-8", errors="ignore").splitlines()
        marker_pair_map = _extract_wrapper_combo_marker_map(lines)
        if not marker_shortcut_enabled:
            marker_pair_map = {}
    existing_wrapper_corners = set(corner_param_map.keys())

    if probe_fn is not None:
        probe = probe_fn
    else:
        probe = lambda lib, corner, device, pol: run_combo_parse_probe(
            lib,
            corner,
            device,
            pol,
        )
    combo_results = []
    discovered_entry_count = len(list(combos or []))
    discovered = set(param_map.keys())
    new_params = set()
    probe_failures = []
    reset_wrapper_on_first_write = bool(overwrite_wrapper or reset_old_wrapper_state)
    clear_all_marker_lines_on_first_write = bool(
        wrapper.exists() and (not marker_shortcut_enabled) and (not reset_wrapper_on_first_write)
    )

    for combo in combos:
        device = str(combo.get("device", "")).strip()
        corner = str(combo.get("corner", "")).strip()
        corner_upper = corner.upper()
        polarity = str(combo.get("polarity", "NMOS")).strip().upper()
        combo_key = f"{device}/{corner}/{polarity}"
        combo_pair = _normalize_combo_marker_pair(polarity, device)
        marker_pairs = marker_pair_map.setdefault(corner_upper, set())
        if (
            marker_shortcut_enabled
            and combo_pair
            and (corner_upper in existing_wrapper_corners)
            and (combo_pair in marker_pairs)
        ):
            combo_results.append(
                {
                    "combo": combo_key,
                    "ok": True,
                    "rounds": 0,
                    "new_params": [],
                    "undefined_params": [],
                    "reason": "Skipped probe: parser success marker hit.",
                }
            )
            continue

        upsert_report = _upsert_wrapper_corner_incremental(
            bsim_path=bsim,
            wrapper_path=wrapper,
            corner=corner,
            param_map=param_map,
            corner_param_map=corner_param_map,
            marker_pair_map=marker_pair_map,
            reset_file=reset_wrapper_on_first_write,
            clear_all_marker_lines=clear_all_marker_lines_on_first_write,
        )
        reset_wrapper_on_first_write = False
        clear_all_marker_lines_on_first_write = False
        param_map = dict(upsert_report.get("param_map", {}))
        corner_param_map = {
            str(k).upper(): dict(v)
            for k, v in dict(upsert_report.get("corner_param_map", {})).items()
            if str(k).strip()
        }
        existing_wrapper_corners.add(corner_upper)

        rounds = 0
        added_for_combo = []
        corner_bucket = corner_param_map.setdefault(corner_upper, {})
        while True:
            rounds += 1
            probe_result = probe(wrapper, corner, device, polarity)
            undefined = [
                _normalize_param_name(x) for x in probe_result.get("undefined_params", [])
            ]
            undefined = [x for x in undefined if x]
            if probe_result.get("ok"):
                if combo_pair:
                    marker_pairs = marker_pair_map.setdefault(corner_upper, set())
                    marker_pairs.add(combo_pair)
                upsert_report = _upsert_wrapper_corner_incremental(
                    bsim_path=bsim,
                    wrapper_path=wrapper,
                    corner=corner,
                    param_map=param_map,
                    corner_param_map=corner_param_map,
                    marker_pair_map=marker_pair_map,
                    reset_file=reset_wrapper_on_first_write,
                    clear_all_marker_lines=clear_all_marker_lines_on_first_write,
                )
                reset_wrapper_on_first_write = False
                clear_all_marker_lines_on_first_write = False
                param_map = dict(upsert_report.get("param_map", {}))
                corner_param_map = {
                    str(k).upper(): dict(v)
                    for k, v in dict(upsert_report.get("corner_param_map", {})).items()
                    if str(k).strip()
                }
                existing_wrapper_corners.add(corner_upper)
                combo_results.append(
                    {
                        "combo": combo_key,
                        "ok": True,
                        "rounds": rounds,
                        "new_params": list(added_for_combo),
                        "undefined_params": [],
                        "reason": "",
                    }
                )
                break

            if undefined:
                first_unresolved = next((name for name in undefined if name not in corner_bucket), "")
                if first_unresolved:
                    already_known = first_unresolved in discovered
                    value = str(
                        param_map.get(first_unresolved, existing_param_map.get(first_unresolved, default_value))
                    ).strip() or str(default_value)
                    corner_bucket[first_unresolved] = value
                    param_map[first_unresolved] = value
                    discovered.add(first_unresolved)
                    if (not already_known) and (first_unresolved not in existing_params):
                        new_params.add(first_unresolved)
                        added_for_combo.append(first_unresolved)
                    upsert_report = _upsert_wrapper_corner_incremental(
                        bsim_path=bsim,
                        wrapper_path=wrapper,
                        corner=corner,
                        param_map=param_map,
                        corner_param_map=corner_param_map,
                        marker_pair_map=marker_pair_map,
                        reset_file=reset_wrapper_on_first_write,
                        clear_all_marker_lines=clear_all_marker_lines_on_first_write,
                    )
                    reset_wrapper_on_first_write = False
                    clear_all_marker_lines_on_first_write = False
                    param_map = dict(upsert_report.get("param_map", {}))
                    corner_param_map = {
                        str(k).upper(): dict(v)
                        for k, v in dict(upsert_report.get("corner_param_map", {})).items()
                        if str(k).strip()
                    }
                    corner_bucket = corner_param_map.setdefault(corner_upper, {})
                    existing_wrapper_corners.add(corner_upper)
                    continue

                first_unresolved = undefined[0]
                skip_reason = _classify_probe_skip_reason(combo, probe_result, undefined=undefined)
                combo_results.append(
                    {
                        "combo": combo_key,
                        "ok": False,
                        "skipped": True,
                        "skip_reason": skip_reason,
                        "rounds": rounds,
                        "new_params": list(added_for_combo),
                        "undefined_params": undefined,
                        "reason": (
                            "No progress: first unresolved parameter remains undefined "
                            f"after assignment ({first_unresolved})."
                        ),
                        "probe_reason": probe_result.get("reason", ""),
                    }
                )
                break

            skip_reason = _classify_probe_skip_reason(combo, probe_result, undefined=[])
            probe_failures.append(
                {
                    "combo": combo_key,
                    "rounds": rounds,
                    "reason": probe_result.get("reason", "Probe failed without Undefined parameter."),
                    "skip_reason": skip_reason,
                    "returncode": probe_result.get("returncode", None),
                }
            )
            combo_results.append(
                {
                    "combo": combo_key,
                    "ok": False,
                    "skipped": True,
                    "skip_reason": skip_reason,
                    "rounds": rounds,
                    "new_params": list(added_for_combo),
                    "undefined_params": [],
                    "reason": probe_result.get("reason", "Probe failed without Undefined parameter."),
                }
            )
            break

    final_corner_param_map = {
        str(k).upper(): dict(v)
        for k, v in corner_param_map.items()
        if str(k).strip()
    }
    final_params = set(param_map.keys())
    for corner_params in final_corner_param_map.values():
        final_params.update(corner_params.keys())
    final_param_count = len(final_params)
    final_param_map = {}
    for key in final_params:
        value = str(param_map.get(key, existing_param_map.get(key, default_value))).strip()
        final_param_map[key] = value or str(default_value)

    corner_changes = []
    all_corners_for_diff = set(existing_corner_sets.keys()) | set(final_corner_param_map.keys())
    for corner_name in sorted(all_corners_for_diff, key=_corner_sort_key):
        old_set = set(existing_corner_sets.get(corner_name, set()))
        new_set = set(final_corner_param_map.get(corner_name, {}).keys())
        added = sorted(new_set - old_set)
        if not added:
            continue
        corner_changes.append(
            {
                "corner": corner_name,
                "added": added,
                "removed": [],
            }
        )

    new_params_final = sorted(final_params - existing_params)
    removed_params = []
    supported_count = sum(1 for item in combo_results if item.get("ok"))
    skipped_count = sum(1 for item in combo_results if item.get("skipped"))
    report_ok = supported_count > 0 or (discovered_entry_count == 0)
    report = {
        "ok": report_ok,
        "wrapper_path": wrapper,
        "param_map": dict(final_param_map),
        "corner_param_map": final_corner_param_map,
        "params": sorted(final_params or discovered),
        "existing_params": sorted(existing_params),
        "final_params": sorted(final_params),
        "new_params": new_params_final,
        "had_new_params": bool(new_params_final),
        "removed_params": removed_params,
        "had_removed_params": False,
        "existing_param_count": existing_param_count,
        "final_param_count": final_param_count,
        "corner_changes": corner_changes,
        "combo_results": combo_results,
        "probe_failures": probe_failures,
        "discovered_entry_count": discovered_entry_count,
        "wrapper_supported_entry_count": supported_count,
        "skipped_entry_count": skipped_count,
    }
    if wrapper.exists():
        supported_corners = {
            str(item.get("combo", "").split("/")[1]).strip().upper()
            for item in combo_results
            if item.get("ok") and "/" in str(item.get("combo", ""))
        }
        skipped_corners = {
            str(item.get("combo", "").split("/")[1]).strip().upper()
            for item in combo_results
            if item.get("skipped") and "/" in str(item.get("combo", ""))
        }
        _prune_unmarked_wrapper_sections(
            wrapper,
            marker_pair_map,
            candidate_corners=sorted(skipped_corners - supported_corners),
        )
        update_solution_wrapper_parser_result(
            bsim_path=bsim,
            wrapper_path=wrapper,
            parser_result=_build_parser_result_summary(report),
        )
    return report


def extract_spice_metadata_blocks(file_path, include_rf_blocks=False):
    """
    Extract metadata blocks that contain 'SPICE MODEL' banners.

    Returns a list of dictionaries with line range, parsed fields and raw block.
    """
    text = Path(file_path).read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    blocks = []
    used_ranges = []

    for idx, line in enumerate(lines):
        if "SPICE MODEL" not in line.upper():
            continue
        # Optionally skip RF banner blocks, e.g. "TSMC RF SPICE MODEL".
        if (not include_rf_blocks) and "RF" in line.upper():
            continue

        # Keep block tightly around the model banner.
        start = idx
        if idx > 0 and _is_star_bar(lines[idx - 1]):
            start = idx - 1

        # Stop after the version section, avoid swallowing large manuals.
        end = idx + 1
        if end < len(lines) and _is_star_bar(lines[end]):
            end += 1

        found_hspice = False
        while end < len(lines):
            if not _is_comment_or_blank(lines[end]):
                break
            upper = lines[end].upper()
            if "HSPICE VERSION" in upper:
                found_hspice = True
            end += 1
            if found_hspice and lines[end - 1].strip() in ("*", ""):
                break

        if any(start >= s and end <= e for s, e in used_ranges):
            continue
        used_ranges.append((start, end))

        block_lines = lines[start:end]
        while block_lines and block_lines[0].strip() == "":
            block_lines.pop(0)
        while block_lines and block_lines[-1].strip() == "":
            block_lines.pop()
        blocks.append(
            {
                "start_line": start + 1,
                "end_line": end,
                "title_line": idx + 1,
                "fields": _parse_fields(block_lines),
                "raw_block": "\n".join(block_lines).rstrip(),
                "is_rf_block": "RF SPICE MODEL" in line.upper(),
            }
        )

    return blocks


def _print_reader_note():
    for line in READER_NOTE_LINES:
        print(line)


def _print_selectable_mos_devices(entries):
    print("Selectable MOS devices:")
    if not entries:
        print("No selectable MOS model/corner entries found.")
        return

    rows = [
        (
            i,
            entry.get("device", ""),
            entry["corner"],
            entry.get("polarity", ""),
            entry.get("definition_source", "-"),
        )
        for i, entry in enumerate(sorted(entries, key=_entry_sort_key), start=1)
    ]
    for line in _format_table(
        rows,
        headers=["No", "Device", "Corner", "Polarity", "Definition source"],
    ):
        print(line)


def print_bsim_model_info(input_spec):
    """Resolve BSIM file, extract metadata blocks and print them."""
    try:
        bsim_path = resolve_bsim_reading_path(input_spec)
    except Exception as exc:
        print(f"[ERR] {exc}")
        return False

    blocks = extract_spice_metadata_blocks(bsim_path, include_rf_blocks=False)
    print("BSIM Metadata Reader")
    print(f"Input spec : {input_spec}")
    print(f"Resolved   : {format_display_path(bsim_path)}")
    _print_reader_note()
    print(f"Blocks found: {len(blocks)}")

    if not blocks:
        print("[WARN] No 'SPICE MODEL' metadata blocks found.")
        return True

    for idx, block in enumerate(blocks, start=1):
        if idx > 1:
            print()
        print(f"[Block {idx}] lines {block['start_line']}-{block['end_line']}")
        print("Raw block:")
        print(block["raw_block"])

    print("\n[OK] BSIM metadata read completed.")
    return True


def print_bsim_mos_info(
    input_spec,
    show_title=True,
    show_context=True,
):
    """Print SPICE version block(s) and selectable MOS model/corner table."""
    try:
        bsim_path = resolve_bsim_reading_path(input_spec)
    except Exception as exc:
        print(f"[ERR] {exc}")
        return False

    # Show both standard and RF metadata blocks.
    blocks = extract_spice_metadata_blocks(bsim_path, include_rf_blocks=True)
    entries = extract_corner_models(bsim_path)

    if show_title:
        print("BSIM MOS Reader")
    if show_context:
        print(f"Input spec : {input_spec}")
        print(f"Resolved   : {format_display_path(bsim_path)}")
    _print_reader_note()
    print(f"Blocks found: {len(blocks)}")

    if not blocks:
        print("[WARN] No 'SPICE MODEL' metadata blocks found.")
        _print_selectable_mos_devices(entries)
        print("\n[OK] BSIM MOS reading completed.")
        return True

    for idx, block in enumerate(blocks, start=1):
        if idx > 1:
            print()
        print(f"[Block {idx}] lines {block['start_line']}-{block['end_line']}")
        print("SPICE version info:")
        print(block["raw_block"])

    print()
    _print_selectable_mos_devices(entries)

    print("\n[OK] BSIM MOS reading completed.")
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Read metadata blocks from a BSIM .l file.")
    parser.add_argument("input_lib", help="BSIM .l path or .lib statement")
    parser.add_argument(
        "--mos",
        action="store_true",
        help="Read MOS-related LIB entries together with SPICE version info",
    )
    args = parser.parse_args()
    fn = print_bsim_mos_info if args.mos else print_bsim_model_info
    raise SystemExit(0 if fn(args.input_lib) else 1)
