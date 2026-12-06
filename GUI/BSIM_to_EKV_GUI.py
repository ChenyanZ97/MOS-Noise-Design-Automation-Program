"""BSIM-to-EKV fitting GUI.

Provides BSIM discovery, parser wrapper generation, fitting controls,
result browsing and converter subprocess orchestration.
"""

from GUI.runtime.paths import APP_ROOT, ROOT, RUNTIME, bootstrap
bootstrap()

import configparser
import gc
import hashlib
import io
import json
import os
import re
import shutil
import sys
import threading
import traceback
from contextlib import redirect_stdout
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEasingCurve, QObject, QProcess, QPropertyAnimation, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QAction, QDesktopServices, QFont, QFontDatabase, QKeySequence, QShortcut
from PySide6.QtSvgWidgets import QGraphicsSvgItem
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QCheckBox, QComboBox, QDialog,
    QFileDialog, QFrame, QGraphicsScene, QGraphicsView, QGridLayout,
    QHeaderView,
    QGroupBox, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMainWindow,
    QMenu, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QScrollArea,
    QSizePolicy, QSplitter, QStackedWidget, QTableWidget, QTableWidgetItem, QToolButton, QVBoxLayout, QWidget,
)

import SLiCAP as sl

_BASE_DIR = ROOT
_GUI_STATE_DIR = _BASE_DIR / "Input_Data" / "ui_state"
_BSIM_EKV_WINDOW_STATE = _GUI_STATE_DIR / "bsim_ekv_fitting.json"


def _repo_root():
    return _BASE_DIR


def _resolve_repo_path(path_text):
    path = Path(str(path_text).strip().strip('"').strip("'").replace("\\", "/"))
    if path.is_absolute():
        return path
    return _repo_root().joinpath(path).resolve()


def _safe_package_name(stem):
    import re

    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(stem or "").strip())
    text = text.strip("._-")
    return text or "unnamed"


def _ekv_package_ini_for_bsim(bsim_path):
    path = _resolve_repo_path(bsim_path)
    stem = _safe_package_name(path.stem)
    suffix = "_wrapper"
    if stem.lower().endswith(suffix):
        stem = stem[: -len(suffix)]
    return _repo_root().joinpath("lib", f"{stem}.ini")


def _repo_python():
    return sys.executable


def _converter_script():
    return APP_ROOT / "BSIM_to_EKV" / "BSIM_to_EKV_Generate_lib.py"


def _display_path(path):
    try:
        return str(Path(path).resolve().relative_to(_repo_root().resolve()))
    except Exception:
        return str(path)


def _read_gui_state(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return {}


def _write_gui_state(path, payload):
    try:
        state_path = Path(path)
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception:
        pass


def _parser_wrapper_error_message(text):
    marker = "MissingParserWrapperError:"
    for line in str(text or "").splitlines():
        if marker in line:
            return line.split(marker, 1)[1].strip()
    return ""


def _parse_metric_length(text):
    raw = str(text or "").strip()
    if not raw:
        return None
    match = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-zµ]*)", raw)
    if not match:
        raise ValueError(f"Invalid length value: {raw}")
    value = float(match.group(1))
    unit = match.group(2).lower()
    scale = {
        "": 1.0,
        "m": 1.0,
        "meter": 1.0,
        "meters": 1.0,
        "nm": 1e-9,
        "um": 1e-6,
        "µm": 1e-6,
        "mm": 1e-3,
    }.get(unit)
    if scale is None:
        raise ValueError(f"Unsupported unit in length value: {raw}. Use m, mm, um, or nm.")
    result = value * scale
    if not result > 0:
        raise ValueError(f"Length value must be positive: {raw}")
    return result


def _format_ini_float(value):
    return "" if value is None else f"{float(value):.6g}"


def _format_range_display(value):
    return "" if value is None else f"{float(value):.3e}"


def _parse_optional_float(text, label):
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.lower().endswith("v"):
        raw = raw[:-1].strip()
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {label}: {text}") from exc


def _parse_optional_positive_int(text, label):
    raw = str(text or "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"Invalid {label}: {text}") from exc
    if value <= 0:
        raise ValueError(f"{label} must be a positive integer.")
    return value


def _ini_section_values(section, keys):
    ini = _repo_root() / "BSIM_to_EKV" / "config" / "EKV_BSIM.ini"
    cp = configparser.ConfigParser(interpolation=None)
    cp.read(ini, encoding="utf-8")
    return {key: cp.get(section, key, fallback="").strip() for key in keys}


def _update_ini_section_values(ini_path, section, values):
    path = Path(ini_path)
    lines = path.read_text(encoding="utf-8").splitlines()
    section_header = f"[{section}]"
    start = next((idx for idx, line in enumerate(lines) if line.strip() == section_header), None)
    if start is None:
        lines.extend(["", section_header])
        start = len(lines) - 1
    end = len(lines)
    for idx in range(start + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            end = idx
            break

    seen = set()
    for idx in range(start + 1, end):
        stripped = lines[idx].strip()
        if not stripped or stripped.startswith(("#", ";")) or "=" not in lines[idx]:
            continue
        key = lines[idx].split("=", 1)[0].strip()
        if key in values:
            lines[idx] = f"{key} = {values[key]}"
            seen.add(key)
    missing = [key for key in values if key not in seen]
    if missing:
        insert_at = end
        for key in missing:
            lines.insert(insert_at, f"{key} = {values[key]}")
            insert_at += 1
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _sanitize_token(value):
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value).strip())
    token = re.sub(r"_+", "_", token).strip("._-")
    return token or "unknown"


def _combo_log_dir_for_bsim(bsim_path, device, corner):
    lib_stem = _sanitize_token(Path(str(bsim_path)).stem)
    combo = _sanitize_token(f"{device}_{corner}")
    return _fitting_log_dir() / f"{lib_stem}_{combo}"


def _fitting_log_dir():
    ini = _repo_root() / "BSIM_to_EKV" / "config" / "EKV_BSIM.ini"
    try:
        cp = configparser.ConfigParser(interpolation=None)
        cp.read(ini, encoding="utf-8")
        value = cp.get("paths", "fitting_log_dir", fallback="").strip()
        if value:
            return _resolve_repo_path(value)
    except Exception:
        pass
    return _repo_root() / "SLiCAP" / "fitting" / "Results"


def _combo_key(device, corner):
    return f"{_sanitize_token(device)}__{_sanitize_token(corner)}"


def _split_result_folder(folder):
    folder = Path(folder)
    ini_root = _repo_root() / "lib"
    packages = []
    if ini_root.exists():
        packages = sorted((p.stem for p in ini_root.glob("*.ini")), key=len, reverse=True)
    for source in packages:
        prefix = source + "_"
        if folder.name.startswith(prefix):
            combo = folder.name[len(prefix):]
            ini_path = ini_root / f"{source}.ini"
            if ini_path.exists():
                cp = configparser.ConfigParser(interpolation=None)
                cp.optionxform = str
                cp.read(ini_path, encoding="utf-8")
                for section in ("devices", "parser", "discovery"):
                    if not cp.has_section(section):
                        continue
                    for _key, raw in cp.items(section):
                        item = _read_json_value(raw)
                        device = str(item.get("device", "")).strip()
                        corner = str(item.get("corner", "")).strip()
                        if _sanitize_token(f"{device}_{corner}") == combo:
                            return source, device, corner
            parts = combo.rsplit("_", 1)
            if len(parts) == 2:
                return source, parts[0], parts[1]
    fitted = sorted(Path(folder).glob("Fitted_parameters_*.md"))
    if fitted:
        combo = fitted[0].stem.replace("Fitted_parameters_", "", 1)
        prefix = Path(folder).name
        source = prefix[: -(len(combo) + 1)] if prefix.endswith("_" + combo) else prefix
        device, corner = combo.split("_", 1) if "_" in combo else (combo, "")
        return source, device, corner
    parts = Path(folder).name.rsplit("_", 2)
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    return Path(folder).name, "", ""


def _scan_fitting_results():
    root = _fitting_log_dir()
    rows = []
    if not root.exists():
        return rows
    for path in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not path.is_dir() or path.name in {"Terminal_output", "Fitting_Log_Spice"}:
            continue
        source, device, corner = _split_result_folder(path)
        if not device or not corner:
            continue
        combo = f"{device} / {corner}"
        lib_copy = next(path.glob(f"EKV_{source}_{device}_{corner}.lib"), None)
        fitted_data = next(path.glob(f"Fitted_parameters_{device}_{corner}.md"), None)
        if fitted_data is None:
            fitted_data = next(path.glob("Fitted_parameters_*.md"), None)
        fitting_graph = next(path.glob(f"noise_fitting_{device}_{corner}.png"), None)
        if fitting_graph is None:
            fitting_graph = next(path.glob("*.png"), None)
        status_path = path / "fit_status.json"
        status = {}
        if status_path.exists():
            status = _read_json_value(status_path.read_text(encoding="utf-8", errors="replace"))
        state = str(status.get("state") or ("success" if fitted_data or lib_copy else "unknown")).strip().lower()
        terminal_output = status.get("terminal_output", "")
        terminal_path = _resolve_repo_path(terminal_output) if terminal_output else None
        generated = path.stat().st_mtime
        for time_key in ("finished_at", "updated_at", "started_at"):
            if status.get(time_key):
                try:
                    generated = datetime.strptime(str(status[time_key]), "%Y-%m-%d %H:%M:%S").timestamp()
                    break
                except Exception:
                    pass
        rows.append({
            "combo": combo,
            "device": device,
            "corner": corner,
            "source": source,
            "state": state,
            "ini_path": _repo_root() / "lib" / f"{_sanitize_token(source)}.ini",
            "generated": generated,
            "folder": path,
            "lib_copy": lib_copy,
            "fitted_data": fitted_data,
            "fitting_graph": fitting_graph,
            "status_path": status_path if status_path.exists() else None,
            "failure_reason": str(status.get("reason", "") or ""),
            "terminal_output": terminal_path if terminal_path and terminal_path.exists() else None,
        })
    rows.sort(key=lambda r: (str(r["source"]).lower(), str(r["device"]).lower(), str(r["corner"]).lower()))
    return rows


def _clear_combo_interface_entry(source, device, corner):
    source = _sanitize_token(source)
    device = _sanitize_token(device)
    corner = _sanitize_token(corner)
    for candidate in (
        _repo_root() / "lib" / "EKV" / f"EKV_{source}_{device}_{corner}.lib",
        _repo_root() / "lib" / "SPICE" / f"SPICE_{source}_{device}_{corner}.lib",
    ):
        if candidate.exists():
            try:
                candidate.unlink()
            except Exception:
                pass
    ini_path = _repo_root() / "lib" / f"{source}.ini"
    if not ini_path.exists():
        return
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(ini_path, encoding="utf-8")
    if not cp.has_section("devices"):
        return
    remove_keys = []
    target_key = _combo_key(device, corner)
    for key, raw in cp.items("devices"):
        item = _read_json_value(raw)
        if key == target_key or (
            str(item.get("device", "")).strip().lower() == str(device).strip().lower()
            and str(item.get("corner", "")).strip().upper() == str(corner).strip().upper()
        ):
            remove_keys.append(key)
            lib_path = item.get("slicap_lib")
            if lib_path:
                try:
                    target = _resolve_repo_path(lib_path)
                    if target.exists():
                        target.unlink()
                    try:
                        target.parent.rmdir()
                    except OSError:
                        pass
                except Exception:
                    pass
    for key in remove_keys:
        cp.remove_option("devices", key)
    with open(ini_path, "w", encoding="utf-8") as handle:
        cp.write(handle)
    text = ini_path.read_text(encoding="utf-8")
    ini_path.write_text(text.rstrip() + "\n", encoding="utf-8")


def _read_json_value(text):
    try:
        return json.loads(str(text).strip())
    except Exception:
        return {}


def _load_parser_success_combos(bsim_path):
    ini_path = _ekv_package_ini_for_bsim(bsim_path)
    if not ini_path.exists():
        return [], ini_path
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(ini_path, encoding="utf-8")
    combos = []
    if cp.has_section("parser"):
        for _key, raw in cp.items("parser"):
            item = _read_json_value(raw)
            if str(item.get("status", "")).lower() != "success":
                continue
            device = str(item.get("device", "")).strip()
            corner = str(item.get("corner", "")).strip()
            polarity = str(item.get("polarity", "")).strip()
            if device and corner:
                combo = {"device": device, "corner": corner, "polarity": polarity}
                for src_key, out_key in (
                    ("l_min", "l_min"),
                    ("l_max", "l_max"),
                    ("w_min", "w_min"),
                    ("w_max", "w_max"),
                ):
                    if item.get(src_key) is not None:
                        combo[out_key] = item.get(src_key)
                combos.append(combo)
    combos.sort(key=lambda x: (x["polarity"], x["device"], x["corner"]))
    return combos, ini_path


def _load_parser_wrapper_paths(bsim_path):
    ini_path = _ekv_package_ini_for_bsim(bsim_path)
    if not ini_path.exists():
        return []
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(ini_path, encoding="utf-8")
    paths = []
    seen = set()
    if cp.has_section("parser"):
        for _key, raw in cp.items("parser"):
            item = _read_json_value(raw)
            if str(item.get("status", "")).lower() != "success" or not item.get("wrapper"):
                continue
            path = _resolve_repo_path(item["wrapper"])
            key = str(path).lower()
            if key not in seen:
                seen.add(key)
                paths.append(path)
    return paths


def _file_sha256(path):
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except Exception:
        return ""


def _wrapper_manifest_bsim_hash(wrapper_path):
    try:
        path = _resolve_repo_path(str(wrapper_path))
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            cleaned = line.lstrip("*").strip()
            if cleaned.startswith("base_bsim_hash:"):
                return cleaned.split(":", 1)[1].strip()
    except Exception:
        return ""
    return ""


def _load_reusable_parser_success_combos(bsim_path):
    combos, ini_path = _load_parser_success_combos(bsim_path)
    if not combos:
        return [], ini_path
    _total, instantiable, _ = _load_discovered_combo_counts(bsim_path)
    if instantiable and len(combos) < instantiable:
        return [], ini_path
    raw_hash = _file_sha256(_resolve_repo_path(str(bsim_path)))
    if not raw_hash:
        return [], ini_path
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(ini_path, encoding="utf-8")
    wrapper_paths = set()
    if cp.has_section("parser"):
        for _key, raw in cp.items("parser"):
            item = _read_json_value(raw)
            if str(item.get("status", "")).lower() == "success" and item.get("wrapper"):
                wrapper_paths.add(str(item["wrapper"]))
    if not wrapper_paths:
        return [], ini_path
    for wrapper in wrapper_paths:
        if _wrapper_manifest_bsim_hash(wrapper) == raw_hash:
            return combos, ini_path
    return [], ini_path


def _load_discovered_combo_counts(bsim_path):
    ini_path = _ekv_package_ini_for_bsim(bsim_path)
    if not ini_path.exists():
        return 0, 0, ini_path
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(ini_path, encoding="utf-8")
    total = instantiable = 0
    if cp.has_section("discovery"):
        for _key, raw in cp.items("discovery"):
            item = _read_json_value(raw)
            total += 1
            if bool(item.get("instantiable")):
                instantiable += 1
    return total, instantiable, ini_path


def _open_local_path(path):
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).resolve())))


def _show_ini_device_info(parent, ini_path, device, corner):
    cp = configparser.ConfigParser()
    cp.optionxform = str
    if not cp.read(ini_path, encoding="utf-8") or not cp.has_section("devices"):
        QMessageBox.warning(parent, "Ini device information", "Could not read [devices] from the selected ini file.")
        return
    preferred_key = f"{device}__{corner}"
    selected_key = None
    selected_payload = None
    for key, value in cp.items("devices"):
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            payload = None
        if key == preferred_key:
            selected_key = key
            selected_payload = payload if payload is not None else value
            break
        if payload and payload.get("device") == device and payload.get("corner") == corner:
            selected_key = key
            selected_payload = payload
    if selected_key is None:
        QMessageBox.information(parent, "Ini device information", f"[devices]\n{preferred_key} = <not found>")
        return
    if isinstance(selected_payload, dict):
        payload_text = json.dumps(selected_payload, indent=2, sort_keys=True)
    else:
        payload_text = str(selected_payload)
    QMessageBox.information(parent, "Ini device information", f"[devices]\n{selected_key} = {payload_text}")


def _bsim_ekv_structure_stylesheet():
    return """
        QDialog#BSIMEKVFittingDialog QFrame#SectionHeaderFrame {
            background-color: transparent;
            border-bottom: 1px solid #b0b0b0;
        }
        QDialog#BSIMEKVFittingDialog QGroupBox#SectionCard {
            border: 1px solid #b0b0b0;
            border-radius: 6px;
            background-color: transparent;
            margin-top: 0px;
        }
        QDialog#BSIMEKVFittingDialog QWidget#SectionBody {
            border: none;
            background-color: transparent;
        }
        QDialog#BSIMEKVFittingDialog QLabel#SectionTitleLabel {
            font-weight: 600;
        }
        QDialog#BSIMEKVFittingDialog QFrame#SettingsSubsection {
            border: 1px solid #b0b0b0;
            border-radius: 6px;
            background-color: transparent;
        }
        QDialog#BSIMEKVFittingDialog QLabel#SettingsSubsectionTitle {
            font-weight: 600;
        }
        QDialog#BSIMEKVFittingDialog QLabel#SettingsFieldLabel {
            font-weight: normal;
        }
        QDialog#BSIMEKVFittingDialog QToolButton#SectionArrowButton {
            border: 1px solid #b0b0b0;
            border-radius: 4px;
            padding: 2px;
        }
    """


def _align_with_host_theme(app: QApplication):
    """Leave the Qt application palette/style under the host GUI's control."""
    app.setStyleSheet("")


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



# Adapter boundary: classes below are developer-owned and may evolve with
# converter package layout, parser-cache semantics, and local path handling.
class _ConverterCollapsibleSection(QGroupBox):
    def __init__(self, title, subtitle="", parent=None):
        super().__init__("", parent)
        self.setObjectName("SectionCard")
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        shell = QVBoxLayout(self)
        shell.setContentsMargins(10, 10, 10, 10)
        shell.setSpacing(0)

        self.header_frame = QFrame()
        self.header_frame.setObjectName("SectionHeaderFrame")
        header_shell = QVBoxLayout(self.header_frame)
        header_shell.setContentsMargins(16, 14, 16, 14)
        header_shell.setSpacing(6)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        self.title_label = QLabel(title)
        self.title_label.setObjectName("SectionTitleLabel")
        self.meta_label = QLabel("")
        self.meta_label.setObjectName("SectionMetaLabel")
        self.toggle_button = QToolButton()
        self.toggle_button.setObjectName("SectionArrowButton")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setChecked(False)
        self.toggle_button.setArrowType(Qt.RightArrow)
        self.toggle_button.toggled.connect(self._set_arrow)
        self.toggle_button.toggled.connect(self._animate_body)
        header.addWidget(self.title_label)
        header.addWidget(self.meta_label)
        header.addStretch(1)
        header.addWidget(self.toggle_button)
        header_shell.addLayout(header)

        self.subtitle = QLabel(subtitle)
        self.subtitle.setObjectName("SectionHint")
        self.subtitle.setWordWrap(True)
        header_shell.addWidget(self.subtitle)
        shell.addWidget(self.header_frame)

        self.body = QWidget()
        self.body.setObjectName("SectionBody")
        self.body.setVisible(False)
        self.body.setMaximumHeight(0)
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(12, 12, 12, 12)
        self.body_layout.setSpacing(8)
        shell.addWidget(self.body)
        self._body_animation = QPropertyAnimation(self.body, b"maximumHeight", self)
        self._body_animation.setDuration(180)
        self._body_animation.setEasingCurve(QEasingCurve.InOutCubic)
        self._body_animation.finished.connect(self._animation_finished)

    def _set_arrow(self, checked):
        self.toggle_button.setArrowType(Qt.DownArrow if checked else Qt.RightArrow)

    def _animate_body(self, checked):
        if checked:
            self.body.setVisible(True)
        self.setSizePolicy(
            QSizePolicy.Expanding,
            QSizePolicy.Expanding if checked else QSizePolicy.Fixed,
        )
        target = self.body.sizeHint().height() if checked else 0
        self._body_animation.stop()
        self._body_animation.setStartValue(self.body.maximumHeight())
        self._body_animation.setEndValue(target)
        self._body_animation.start()

    def _animation_finished(self):
        if not self.toggle_button.isChecked():
            self.body.setVisible(False)
        self.updateGeometry()

    def set_expanded(self, expanded):
        self.toggle_button.setChecked(bool(expanded))

    def refresh_height(self):
        if self.toggle_button.isChecked():
            self.body.setMaximumHeight(self.body.sizeHint().height())
        self.updateGeometry()


class FittingPreviewDialog(QDialog):
    FIELD_COLUMNS = {
        1: ("Wmax", "w_max"),
        2: ("Wmin", "w_min"),
        3: ("Lmax", "l_max"),
        4: ("Lmin", "l_min"),
    }

    def __init__(self, parent, combos):
        super().__init__(parent)
        self.setWindowTitle("Fitting Preview")
        self.resize(860, 420)
        self._building = False
        self._rows = []
        self._accepted_combos = None
        self._build_ui(combos)

    def _build_ui(self, combos):
        layout = QVBoxLayout(self)
        info = QLabel(
            "Confirm the effective fitting range for each combo. Auto values come from each combo's adaptive BSIM range."
        )
        info.setWordWrap(True)
        layout.addWidget(info)
        self._table = QTableWidget(0, 6)
        self._table.setObjectName("ConverterTable")
        self._table.setHorizontalHeaderLabels(["Combo", "Wmax", "Wmin", "Lmax", "Lmin", "State"])
        header = self._table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        for col in range(1, 5):
            header.setSectionResizeMode(col, QHeaderView.Stretch)
        header.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self._table.setColumnWidth(0, 180)
        self._table.setColumnWidth(5, 92)
        self._table.verticalHeader().setVisible(False)
        self._table.setAlternatingRowColors(False)
        self._table.setShowGrid(False)
        self._table.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self._table, 1)
        self._building = True
        for combo in combos:
            self._add_combo_row(combo)
        self._building = False
        button_row = QHBoxLayout()
        button_row.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        confirm_btn = QPushButton("Confirm fitting")
        confirm_btn.setObjectName("PrimaryActionButton")
        confirm_btn.clicked.connect(self._confirm)
        button_row.addWidget(cancel_btn)
        button_row.addWidget(confirm_btn)
        layout.addLayout(button_row)

    def _auto_values_for_combo(self, combo):
        values = {}
        for key in ("w_min", "w_max", "l_min", "l_max"):
            try:
                values[key] = float(combo[key])
            except Exception:
                values[key] = None
        return values

    def _add_combo_row(self, combo):
        row = self._table.rowCount()
        self._table.insertRow(row)
        values = self._auto_values_for_combo(combo)
        has_auto = all(values.get(key) is not None for key in ("w_min", "w_max", "l_min", "l_max"))
        row_state = {
            "combo": dict(combo),
            "auto": dict(values) if has_auto else None,
            "values": dict(values),
            "edited": set(),
            "state": "Auto" if has_auto else "Need input",
        }
        self._rows.append(row_state)
        combo_item = QTableWidgetItem(f"{combo.get('device', '')} / {combo.get('corner', '')}")
        combo_item.setFlags(combo_item.flags() & ~Qt.ItemIsEditable)
        combo_item.setTextAlignment(Qt.AlignCenter)
        self._table.setItem(row, 0, combo_item)
        for col, (_label, key) in self.FIELD_COLUMNS.items():
            item = QTableWidgetItem(_format_range_display(values.get(key)))
            item.setTextAlignment(Qt.AlignCenter)
            self._table.setItem(row, col, item)
        state_item = QTableWidgetItem(row_state["state"])
        state_item.setFlags(state_item.flags() & ~Qt.ItemIsEditable)
        state_item.setTextAlignment(Qt.AlignCenter)
        self._table.setItem(row, 5, state_item)

    def _set_state(self, row, state):
        self._rows[row]["state"] = state
        item = self._table.item(row, 5)
        if item is not None:
            item.setText(state)

    def _on_item_changed(self, item):
        if self._building or item is None:
            return
        row = item.row()
        col = item.column()
        if col not in self.FIELD_COLUMNS or row >= len(self._rows):
            return
        label, key = self.FIELD_COLUMNS[col]
        raw = item.text().strip()
        if not raw:
            self._rows[row]["values"][key] = None
            self._rows[row]["edited"].add(key)
            self._set_state(row, "Need input")
            return
        try:
            value = _parse_metric_length(raw)
        except Exception:
            self._rows[row]["values"][key] = None
            self._rows[row]["edited"].add(key)
            self._set_state(row, "Error")
            item.setToolTip(f"Invalid {label}: {raw}")
            return
        self._rows[row]["values"][key] = value
        self._rows[row]["edited"].add(key)
        item.setToolTip("")
        self._building = True
        item.setText(_format_range_display(value))
        self._building = False
        self._set_state(row, "User input")

    def _validate_row(self, row):
        data = self._rows[row]
        values = data["values"]
        missing = [key for key in ("w_min", "w_max", "l_min", "l_max") if values.get(key) is None]
        if missing:
            return False, f"{self._table.item(row, 0).text()}: missing {', '.join(missing)}."
        if values["w_max"] <= values["w_min"]:
            return False, f"{self._table.item(row, 0).text()}: Wmax must be greater than Wmin."
        if values["l_max"] <= values["l_min"]:
            return False, f"{self._table.item(row, 0).text()}: Lmax must be greater than Lmin."
        return True, ""

    def _outside_auto_warnings(self):
        warnings = []
        for row, data in enumerate(self._rows):
            auto = data.get("auto")
            if not auto:
                continue
            values = data["values"]
            fields = []
            if values["w_min"] < auto["w_min"]:
                fields.append("Wmin below auto")
            if values["w_max"] > auto["w_max"]:
                fields.append("Wmax above auto")
            if values["l_min"] < auto["l_min"]:
                fields.append("Lmin below auto")
            if values["l_max"] > auto["l_max"]:
                fields.append("Lmax above auto")
            if fields:
                warnings.append(f"{self._table.item(row, 0).text()}: {', '.join(fields)}")
        return warnings

    def _confirm(self):
        errors = []
        for row in range(len(self._rows)):
            ok, message = self._validate_row(row)
            if not ok:
                self._set_state(row, "Error")
                errors.append(message)
        if errors:
            QMessageBox.critical(self, "Invalid fitting range", "\n".join(errors[:12]))
            return
        warnings = self._outside_auto_warnings()
        if warnings:
            answer = QMessageBox.warning(
                self,
                "Fitting range outside adaptive range",
                "Some fitting ranges exceed their adaptive BSIM range:\n\n"
                + "\n".join(warnings[:12])
                + "\n\nContinue fitting?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
        accepted = []
        for data in self._rows:
            combo = dict(data["combo"])
            values = data["values"]
            combo["fitting_range"] = {
                "Lmin": float(values["l_min"]),
                "Lmax": float(values["l_max"]),
                "Wmin": float(values["w_min"]),
                "Wmax": float(values["w_max"]),
            }
            combo["fitting_range_state"] = data["state"]
            accepted.append(combo)
        self._accepted_combos = accepted
        self.accept()

    @classmethod
    def get_combos(cls, parent, combos):
        dialog = cls(parent, combos)
        if dialog.exec() == QDialog.Accepted:
            return dialog._accepted_combos or []
        return None


class BSIMEKVFittingWindow(QDialog):

    def __init__(self, gui: "MOSDesignGUI"):
        super().__init__(gui)
        self.gui = gui
        self.setObjectName("BSIMEKVFittingDialog")
        self.setWindowTitle("BSIM-EKV fitting")
        self.setModal(False)
        self.setMinimumSize(980, 720)
        self.setStyleSheet(_bsim_ekv_structure_stylesheet())
        self._process: QProcess | None = None
        self._current_action = ""
        self._fit_queue: list[dict] = []
        self._fit_total = 0
        self._fit_failed = False
        self._current_fit_combo: dict | None = None
        self._reading_ready = False
        self._parser_ready = False
        self._detail_log = ""
        self._command_log = ""
        self._combo_checks: list[tuple[QCheckBox, dict]] = []
        self._result_rows: list[dict] = []
        self._pending_clear_all_results: list[dict] = []
        self._loading_defaults = False
        self._build()
        self._prefill_bsim()

    def _state_fields(self):
        return {
            "generation": self._generation_edit,
            "grid_num": self._grid_num_edit,
            "vgs_start": self._vgs_start_edit,
            "vgs_stop": self._vgs_stop_edit,
            "vdd": self._vdd_edit,
            "vss": self._vss_edit,
            "vds": self._vds_edit,
            "npts": self._npts_edit,
            "npts_id": self._npts_id_edit,
        }

    def _save_window_state(self):
        selected = [
            _combo_key(combo.get("device", ""), combo.get("corner", ""))
            for cb, combo in self._combo_checks
            if cb.isChecked()
        ]
        payload = {
            "bsim_lib": self._bsim_edit.text().strip(),
            "settings": {key: edit.text().strip() for key, edit in self._state_fields().items()},
            "selected_combos": selected,
            "sections": {
                "settings": self._settings_section.toggle_button.isChecked(),
                "combos": self._combo_section.toggle_button.isChecked(),
                "results": self._results_section.toggle_button.isChecked(),
            },
        }
        _write_gui_state(_BSIM_EKV_WINDOW_STATE, payload)

    def _restore_parser_history(self, state):
        try:
            bsim = self._selected_bsim_path()
        except Exception:
            return
        combos, _ini_path = _load_reusable_parser_success_combos(bsim)
        if not combos:
            combos, _ini_path = _load_parser_success_combos(bsim)
        if not combos:
            total, instantiable, _ini_path = _load_discovered_combo_counts(bsim)
            if total or instantiable:
                self._reading_ready = True
                self._parse_btn.setEnabled(True)
                self._status.setText(
                    f"Restored BSIM reading history. Discovered {total} combos; "
                    f"{instantiable} appear M1/.MODEL instantiable."
                )
            return
        self._reading_ready = True
        self._parser_ready = True
        self._parse_btn.setEnabled(True)
        self._view_parsed_lib_btn.setEnabled(bool(self._current_parser_wrapper_paths()))
        self._render_combos(combos)
        selected = set(state.get("selected_combos", []))
        for cb, combo in self._combo_checks:
            cb.setChecked(_combo_key(combo.get("device", ""), combo.get("corner", "")) in selected)
        self._update_combo_selection_state()
        self._status.setText(f"Restored parser history. {len(combos)} combos can enter fitting.")

    def _restore_window_state(self):
        state = _read_gui_state(_BSIM_EKV_WINDOW_STATE)
        if not state:
            return
        self._loading_defaults = True
        try:
            bsim_lib = str(state.get("bsim_lib", "")).strip()
            if bsim_lib:
                self._bsim_edit.setText(bsim_lib)
            settings = state.get("settings", {})
            if isinstance(settings, dict):
                for key, edit in self._state_fields().items():
                    if key in settings:
                        edit.setText(str(settings.get(key, "")))
        finally:
            self._loading_defaults = False
        self._restore_parser_history(state)
        sections = state.get("sections", {})
        if isinstance(sections, dict):
            self._settings_section.set_expanded(bool(sections.get("settings", False)))
            if self._combo_checks:
                self._combo_section.set_expanded(bool(sections.get("combos", True)))
            self._results_section.set_expanded(bool(sections.get("results", False)))

    def closeEvent(self, event):
        self._save_window_state()
        if self._process is not None:
            process = self._process
            self._process = None
            process.kill()
            process.waitForFinished(3000)
        super().closeEvent(event)

    def _settings_subsection(self, title, tooltip):
        frame = QFrame()
        frame.setObjectName("SettingsSubsection")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(10)
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(8)
        title_label = QLabel(title)
        title_label.setObjectName("SettingsSubsectionTitle")
        help_label = QLabel("?")
        help_label.setObjectName("SettingsHelpIcon")
        help_label.setAlignment(Qt.AlignCenter)
        help_label.setToolTip(tooltip)
        header.addWidget(title_label)
        header.addWidget(help_label)
        header.addStretch(1)
        layout.addLayout(header)
        return frame, layout

    def _settings_row(self):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        return row

    def _settings_label(self, text, width):
        label = QLabel(text)
        label.setObjectName("SettingsFieldLabel")
        label.setFixedWidth(width)
        return label

    def _build(self):
        shell = QVBoxLayout(self)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self._content_scroll = QScrollArea()
        self._content_scroll.setObjectName("BSIMEKVFittingScroll")
        self._content_scroll.setWidgetResizable(True)
        self._content_scroll.setFrameShape(QFrame.NoFrame)
        self._content_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._content_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._content_page = QWidget()
        self._content_page.setObjectName("BSIMEKVFittingPage")
        root = QVBoxLayout(self._content_page)
        root.setContentsMargins(18, 18, 18, 18)
        root.setSpacing(14)
        self._content_scroll.setWidget(self._content_page)
        shell.addWidget(self._content_scroll, 1)

        lib_box = QGroupBox("Library selection")
        lib_layout = QHBoxLayout(lib_box)
        self._bsim_edit = QLineEdit()
        self._bsim_edit.textEdited.connect(self._reset_after_input_change)
        self._browse_btn = QPushButton("Browse")
        self._browse_btn.clicked.connect(self._browse_bsim)
        lib_layout.addWidget(QLabel("BSIM lib:"))
        lib_layout.addWidget(self._bsim_edit, 1)
        lib_layout.addWidget(self._browse_btn)
        root.addWidget(lib_box)
        read_box = QGroupBox("Reading BSIM Lib")
        read_layout = QVBoxLayout(read_box)
        read_btn_row = QHBoxLayout()
        self._read_btn = QPushButton("Read BSIM lib")
        self._read_btn.clicked.connect(self._read_bsim)
        read_btn_row.addWidget(self._read_btn)
        read_btn_row.addWidget(QLabel(">>>"))
        self._open_list_btn = QPushButton("View Results")
        self._open_list_btn.setEnabled(False)
        self._open_list_btn.clicked.connect(self._open_bsim_list)
        read_btn_row.addWidget(self._open_list_btn)
        read_btn_row.addStretch()
        read_layout.addLayout(read_btn_row)
        self._status = QLabel("Select a BSIM library to begin.")
        self._status.setWordWrap(True)
        read_layout.addWidget(self._status)
        parse_row = QHBoxLayout()
        self._parse_btn = QPushButton("Parse BSIM lib")
        self._parse_btn.clicked.connect(self._parse_bsim)
        self._parse_btn.setEnabled(False)
        parse_row.addStretch()
        parse_row.addWidget(self._parse_btn)
        parse_row.addWidget(QLabel(">>>"))
        self._view_parsed_lib_btn = QPushButton("View/Edit Parsed lib")
        self._view_parsed_lib_btn.clicked.connect(self._open_parsed_lib)
        self._view_parsed_lib_btn.setEnabled(False)
        parse_row.addWidget(self._view_parsed_lib_btn)
        read_layout.addLayout(parse_row)
        root.addWidget(read_box)

        self._settings_section = _ConverterCollapsibleSection(
            "Settings",
            "Tune optional fitting, optimizer, and ngspice simulation controls.",
        )
        settings_outer = self._settings_section.body_layout
        settings_outer.setSpacing(8)
        control_hint = (
            "Optional optimizer controls.\n"
            "Generation applies to stage1, stage2, and noise generations together.\n"
            "Blank fields keep the current EKV_BSIM.ini value."
        )
        simulation_hint = (
            "Optional ngspice sampling controls.\n"
            "Blank fields keep the current EKV_BSIM.ini value.\n"
            "Vgs range maps to vgs_start/vgs_stop.\n"
            "Sample counts map to npts and npts_id."
        )

        control_box, control_layout = self._settings_subsection("Fitting control", control_hint)
        self._generation_edit = QLineEdit()
        self._grid_num_edit = QLineEdit()
        control_row = self._settings_row()
        control_row.addWidget(self._settings_label("Generation", 78))
        control_row.addWidget(self._generation_edit)
        control_row.addSpacing(18)
        control_row.addWidget(self._settings_label("Grid number", 92))
        control_row.addWidget(self._grid_num_edit)
        control_row.addStretch(1)
        control_layout.addLayout(control_row)
        settings_outer.addWidget(control_box)

        sim_box, sim_layout = self._settings_subsection("NGspice simulation", simulation_hint)
        self._vgs_start_edit = QLineEdit()
        self._vgs_stop_edit = QLineEdit()
        self._vdd_edit = QLineEdit()
        self._vss_edit = QLineEdit()
        self._vds_edit = QLineEdit()
        self._npts_edit = QLineEdit()
        self._npts_id_edit = QLineEdit()
        vgs_row = self._settings_row()
        vgs_row.addWidget(self._settings_label("Vgs range", 92))
        vgs_row.addWidget(self._vgs_start_edit)
        vgs_row.addWidget(QLabel("~"), 0, Qt.AlignCenter)
        vgs_row.addWidget(self._vgs_stop_edit)
        vgs_row.addStretch(1)
        sim_layout.addLayout(vgs_row)
        bias_row = self._settings_row()
        bias_row.addWidget(self._settings_label("Vdd", 92))
        bias_row.addWidget(self._vdd_edit)
        bias_row.addSpacing(18)
        bias_row.addWidget(self._settings_label("Vss", 36))
        bias_row.addWidget(self._vss_edit)
        bias_row.addSpacing(18)
        bias_row.addWidget(self._settings_label("Vds", 36))
        bias_row.addWidget(self._vds_edit)
        bias_row.addStretch(1)
        sim_layout.addLayout(bias_row)
        sample_row = self._settings_row()
        sample_row.addWidget(self._settings_label("Number of Vgs samples per device", 236))
        sample_row.addWidget(self._npts_edit)
        sample_row.addSpacing(18)
        sample_row.addWidget(self._settings_label("Number of noise simulations per device", 278))
        sample_row.addWidget(self._npts_id_edit)
        sample_row.addStretch(1)
        sim_layout.addLayout(sample_row)
        settings_outer.addWidget(sim_box)

        for edit in (
            self._generation_edit,
            self._grid_num_edit,
            self._vgs_start_edit,
            self._vgs_stop_edit,
            self._vdd_edit,
            self._vss_edit,
            self._vds_edit,
            self._npts_edit,
            self._npts_id_edit,
        ):
            edit.setFixedWidth(128)
        button_row = QHBoxLayout()
        button_row.addStretch()
        self._settings_btn = QPushButton("Open EKV_BSIM.ini")
        self._settings_btn.clicked.connect(self._open_settings)
        button_row.addWidget(self._settings_btn)
        settings_outer.addLayout(button_row)
        root.addWidget(self._settings_section)
        self._combo_section = _ConverterCollapsibleSection(
            "Transistors for fitting",
            "Choose device and corner combinations that should enter fitting.",
        )
        combo_layout = self._combo_section.body_layout
        self._combo_summary = QLabel("")
        self._combo_summary.setVisible(False)
        self._combo_table = QTableWidget(0, 3)
        self._combo_table.setObjectName("ConverterTable")
        self._combo_table.setHorizontalHeaderLabels(["Device", "Polarity", "Corners"])
        self._combo_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._combo_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._combo_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self._combo_table.verticalHeader().setVisible(False)
        self._combo_table.setMinimumHeight(320)
        self._combo_table.setShowGrid(False)
        self._combo_table.setAlternatingRowColors(False)
        self._combo_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self._combo_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._combo_table.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        combo_layout.addWidget(self._combo_table, 1)
        fit_row = QHBoxLayout()
        fit_row.addStretch()
        self._fit_btn = QPushButton("Start fitting")
        self._fit_btn.setObjectName("PrimaryActionButton")
        self._fit_btn.setEnabled(False)
        self._fit_btn.clicked.connect(self._start_fitting)
        fit_row.addWidget(self._fit_btn)
        combo_layout.addLayout(fit_row)
        root.addWidget(self._combo_section)
        self._results_section = _ConverterCollapsibleSection(
            "Fitting results",
            "Inspect stored results, open result folders, or clear selected generated artifacts.",
        )
        results_layout = self._results_section.body_layout
        self._results_table = QTableWidget(0, 7)
        self._results_table.setObjectName("ConverterTable")
        self._results_table.setHorizontalHeaderLabels(["", "Combo", "State", "Source", "Ini file", "Generated time", "Folder"])
        self._results_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self._results_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self._results_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self._results_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self._results_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeToContents)
        self._results_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeToContents)
        self._results_table.horizontalHeader().setSectionResizeMode(6, QHeaderView.Stretch)
        self._results_table.verticalHeader().setVisible(False)
        self._results_table.setMinimumHeight(220)
        self._results_table.setShowGrid(False)
        self._results_table.setAlternatingRowColors(False)
        self._results_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self._results_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self._results_table.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._results_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self._results_table.customContextMenuRequested.connect(self._open_results_context_menu)
        results_layout.addWidget(self._results_table)
        result_btn_row = QHBoxLayout()
        result_btn_row.addStretch()
        self._clear_results_btn = QPushButton("Clear selected")
        self._clear_results_btn.clicked.connect(self._clear_selected_results)
        result_btn_row.addWidget(self._clear_results_btn)
        results_layout.addLayout(result_btn_row)
        root.addWidget(self._results_section)
        progress_box = QGroupBox("Progress")
        progress_layout = QHBoxLayout(progress_box)
        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress_label = QLabel("0%")
        self._progress_label.setMinimumWidth(120)
        progress_layout.addWidget(self._progress, 1)
        progress_layout.addWidget(self._progress_label)
        root.addWidget(progress_box)
        root.addStretch(1)
        self._refresh_results_table()

    def _prefill_bsim(self):
        self._loading_defaults = True
        default = _repo_root() / "lib" / "BSIM"
        self._bsim_edit.setText(str(default))
        try:
            fitting_controls = _ini_section_values(
                "fitting_controls",
                ("stage1_n_gen", "grid_num"),
            )
            fitting_cfg = _ini_section_values(
                "Fitting_cfg_gm_noise",
                ("npts", "npts_id"),
            )
            ngspice_cfg = _ini_section_values(
                "get_ngspice_result",
                ("vgs_start", "vgs_stop", "vdd", "vs", "vds"),
            )
            self._generation_edit.setPlaceholderText(fitting_controls.get("stage1_n_gen", "ini"))
            self._grid_num_edit.setPlaceholderText(fitting_controls.get("grid_num", "ini"))
            self._vgs_start_edit.setPlaceholderText(ngspice_cfg.get("vgs_start", "ini"))
            self._vgs_stop_edit.setPlaceholderText(ngspice_cfg.get("vgs_stop", "ini"))
            self._vdd_edit.setPlaceholderText(ngspice_cfg.get("vdd", "ini"))
            self._vss_edit.setPlaceholderText(ngspice_cfg.get("vs", "ini"))
            self._vds_edit.setPlaceholderText(ngspice_cfg.get("vds", "ini"))
            self._npts_edit.setPlaceholderText(fitting_cfg.get("npts", "ini"))
            self._npts_id_edit.setPlaceholderText(fitting_cfg.get("npts_id", "ini"))
        except Exception:
            pass
        self._loading_defaults = False
        self._restore_window_state()

    def _save_gui_settings(self):
        generation = _parse_optional_positive_int(self._generation_edit.text(), "Generation")
        grid_num = _parse_optional_positive_int(self._grid_num_edit.text(), "Grid number")
        fitting_control_values = {}
        if generation is not None:
            fitting_control_values["stage1_n_gen"] = str(generation)
            fitting_control_values["stage2_n_gen"] = str(generation)
            fitting_control_values["noise_n_gen"] = str(generation)
        if grid_num is not None:
            fitting_control_values["grid_num"] = str(grid_num)
        if fitting_control_values:
            _update_ini_section_values(_repo_root() / "BSIM_to_EKV" / "config" / "EKV_BSIM.ini", "fitting_controls", fitting_control_values)

        npts = _parse_optional_positive_int(self._npts_edit.text(), "Number of Vgs samples per device")
        npts_id = _parse_optional_positive_int(self._npts_id_edit.text(), "Number of noise simulations per device")
        fitting_cfg_values = {}
        if npts is not None:
            fitting_cfg_values["npts"] = str(npts)
        if npts_id is not None:
            fitting_cfg_values["npts_id"] = str(npts_id)
        if fitting_cfg_values:
            _update_ini_section_values(_repo_root() / "BSIM_to_EKV" / "config" / "EKV_BSIM.ini", "Fitting_cfg_gm_noise", fitting_cfg_values)

        ngspice_fields = {
            "vgs_start": (self._vgs_start_edit.text(), "Vgs range minimum"),
            "vgs_stop": (self._vgs_stop_edit.text(), "Vgs range maximum"),
            "vdd": (self._vdd_edit.text(), "Vdd"),
            "vs": (self._vss_edit.text(), "Vss"),
            "vds": (self._vds_edit.text(), "Vds"),
        }
        ngspice_values = {}
        for key, (raw, label) in ngspice_fields.items():
            parsed_value = _parse_optional_float(raw, label)
            if parsed_value is not None:
                ngspice_values[key] = _format_ini_float(parsed_value)
        if ngspice_values:
            _update_ini_section_values(_repo_root() / "BSIM_to_EKV" / "config" / "EKV_BSIM.ini", "get_ngspice_result", ngspice_values)

    def _selected_bsim_path(self):
        text = self._bsim_edit.text().strip()
        if not text:
            raise ValueError("Select a BSIM library first.")
        path = _resolve_repo_path(text)
        if path.name.lower().endswith("_wrapper.l"):
            raise ValueError("Select the original BSIM library, not a generated wrapper.")
        if not path.exists():
            raise ValueError(f"BSIM library does not exist: {path}")
        return path

    def _browse_bsim(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Select BSIM library", str(_repo_root() / "lib" / "BSIM"),
            "BSIM Library Files (*.l *.lib);;All files (*)")
        if path:
            self._bsim_edit.setText(path)
            self._reset_after_input_change()

    def _open_settings(self):
        _open_local_path(_repo_root() / "BSIM_to_EKV" / "config" / "EKV_BSIM.ini")

    def _reset_after_input_change(self):
        if self._loading_defaults or self._process is not None:
            return
        self._reading_ready = False
        self._parser_ready = False
        self._detail_log = ""
        self._fit_queue = []
        self._fit_total = 0
        self._fit_failed = False
        self._current_fit_combo = None
        self._clear_combo_layout()
        self._status.setText("Input changed. Run Read BSIM lib again.")
        self._parse_btn.setEnabled(False)
        self._view_parsed_lib_btn.setEnabled(False)
        self._open_list_btn.setEnabled(False)
        self._fit_btn.setEnabled(False)
        self._set_progress(0, "Idle")
        self.gui._bsim_status_lbl.setText("")
        self.gui._bsim_status_lbl.setStyleSheet("")

    def _set_busy(self, busy, text=""):
        has_bsim = bool(self._bsim_edit.text().strip())
        self._read_btn.setEnabled((not busy) and has_bsim)
        self._settings_btn.setEnabled(not busy)
        self._browse_btn.setEnabled(not busy)
        self._bsim_edit.setEnabled(not busy)
        self._parse_btn.setEnabled((not busy) and self._reading_ready)
        self._view_parsed_lib_btn.setEnabled((not busy) and self._parser_ready and bool(self._current_parser_wrapper_paths()))
        self._open_list_btn.setEnabled((not busy) and bool(self._detail_log))
        self._fit_btn.setEnabled((not busy) and bool(self._selected_combos()))
        if text:
            self._status.setText(text)

    def _set_progress(self, percent, label):
        value = max(0, min(100, int(round(float(percent)))))
        self._progress.setValue(value)
        label = str(label or "").strip()
        self._progress_label.setText(f"{value}%" if label.lower() == "idle" or not label else f"{label} {value}%")

    def _append_log(self, text):
        if text:
            remaining = self._handle_progress_line(str(text))
            if not remaining.strip():
                return
            self._command_log = (self._command_log + "\n" + remaining.rstrip()).strip()
            if self._current_action == "bsimreading":
                self._detail_log = (self._detail_log + "\n" + remaining.rstrip()).strip()
                self._open_list_btn.setEnabled((self._process is None) and bool(self._detail_log))

    def _current_parser_wrapper_paths(self):
        try:
            return [path for path in _load_parser_wrapper_paths(self._selected_bsim_path()) if path.exists()]
        except Exception:
            return []

    def _open_parsed_lib(self):
        wrappers = self._current_parser_wrapper_paths()
        if not wrappers:
            QMessageBox.information(self, "Parsed BSIM lib", "No parsed wrapper file is available yet. Run Parse BSIM lib first.")
            return
        _open_local_path(wrappers[0])

    def _handle_progress_line(self, text):
        remaining = []
        for line in str(text).splitlines():
            if line.startswith("GUI_PROGRESS "):
                payload = _read_json_value(line[len("GUI_PROGRESS "):])
                label = str(payload.get("stage", "") or self._current_action or "Progress")
                detail = str(payload.get("detail", "")).strip()
                if detail:
                    label = f"{label}: {detail}"
                self._set_progress(payload.get("percent", 0), label)
                continue
            remaining.append(line)
        return "\n".join(remaining)

    def _open_bsim_list(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("BSIM Reading Results")
        dialog.resize(920, 620)
        layout = QVBoxLayout(dialog)
        report = QPlainTextEdit()
        report.setReadOnly(True)
        report.setLineWrapMode(QPlainTextEdit.NoWrap)
        report.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        report.setPlainText(self._detail_log or "No BSIM reading results are available yet.")
        layout.addWidget(report)
        close_row = QHBoxLayout()
        close_row.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(dialog.close)
        close_row.addWidget(close_btn)
        layout.addLayout(close_row)
        dialog.exec()

    def _run_converter(self, action, args, auto_confirm=False):
        if self._process is not None:
            QMessageBox.information(self, "Busy", "A converter command is already running.")
            return
        try:
            self._save_gui_settings()
        except Exception as exc:
            QMessageBox.critical(self, "Converter settings", str(exc))
            return
        self._current_action = action
        self._set_busy(True, f"Running {action}...")
        self._command_log = ""
        if action == "bsimreading":
            self._detail_log = ""
            self._open_list_btn.setEnabled(False)
            self._view_parsed_lib_btn.setEnabled(False)
            self._set_progress(0, "Reading")
        elif action == "parser":
            self._parser_ready = False
            self._view_parsed_lib_btn.setEnabled(False)
            self._set_progress(0, "Parsing")
        elif action == "fitting" and self._fit_total:
            done = self._fit_total - len(self._fit_queue) - 1
            self._set_progress(100 * max(0, done) / self._fit_total, "Fitting")
        elif action == "fittinglog":
            self._set_progress(0, "Cleanup")
        self._append_log(f"$ {_repo_python()} {_converter_script()} {' '.join(map(str, args))}")
        proc = QProcess(self)
        proc.setWorkingDirectory(str(_repo_root()))
        proc.setProgram(_repo_python())
        proc.setArguments(["-m", "BSIM_to_EKV.BSIM_to_EKV_Generate_lib", *[str(a) for a in args]])
        proc.readyReadStandardOutput.connect(
            lambda p=proc: self._append_log(bytes(p.readAllStandardOutput()).decode(errors="replace")))
        proc.readyReadStandardError.connect(
            lambda p=proc: self._append_log(bytes(p.readAllStandardError()).decode(errors="replace")))
        proc.finished.connect(self._command_finished)
        if auto_confirm:
            proc.started.connect(lambda p=proc: p.write(b"y\ny\ny\n"))
        self._process = proc
        proc.start()

    def _read_bsim(self):
        try:
            bsim = self._selected_bsim_path()
        except Exception as exc:
            QMessageBox.critical(self, "BSIM library", str(exc))
            return
        self._clear_combo_layout()
        self._reading_ready = False
        self._parser_ready = False
        self._parse_btn.setEnabled(False)
        self._view_parsed_lib_btn.setEnabled(False)
        self._run_converter("bsimreading", ["--bsimreading", str(bsim)])

    def _parse_bsim(self):
        if not self._reading_ready:
            QMessageBox.information(self, "Read BSIM lib first", "Run Read BSIM lib successfully before parsing.")
            return
        try:
            bsim = self._selected_bsim_path()
        except Exception as exc:
            QMessageBox.critical(self, "BSIM library", str(exc))
            return
        combos, ini_path = _load_reusable_parser_success_combos(bsim)
        if combos:
            self._status.setText(
                f"Parser cache reused. {len(combos)} combos can enter fitting.")
            self._render_combos(combos)
            self._parser_ready = True
            self._view_parsed_lib_btn.setEnabled(bool(self._current_parser_wrapper_paths()))
            self._set_progress(100, "Parsing")
            self.gui._bsim_status_lbl.setStyleSheet("color: green")
            self.gui._bsim_status_lbl.setText("OK")
            return
        self._run_converter("parser", ["--bsimlib_parser", str(bsim)])

    def _command_finished(self, exit_code, _exit_status):
        action = self._current_action
        self._process = None
        ok = int(exit_code) == 0
        self._set_busy(False)
        if action == "bsimreading":
            self._set_progress(100 if ok else 0, "Reading")
        elif action == "parser":
            self._set_progress(100 if ok else 0, "Parsing")
        elif action == "fittinglog":
            self._set_progress(100 if ok else 0, "Cleanup")
        if action == "bsimreading":
            self._finish_reading(ok)
        elif action == "parser":
            self._finish_parser(ok)
        elif action == "fitting":
            self._finish_one_fit(ok)
        elif action == "fittinglog":
            self._finish_fittinglog(ok)

    def _finish_reading(self, ok):
        if not ok:
            self._reading_ready = False
            self._parse_btn.setEnabled(False)
            self._open_list_btn.setEnabled(bool(self._detail_log))
            self._status.setText("BSIM reading failed.")
            self.gui._bsim_status_lbl.setStyleSheet("color: red")
            self.gui._bsim_status_lbl.setText("Failed")
            return
        bsim = self._selected_bsim_path()
        total, instantiable, ini_path = _load_discovered_combo_counts(bsim)
        self._reading_ready = True
        self._parse_btn.setEnabled(True)
        self._open_list_btn.setEnabled(bool(self._detail_log))
        self._status.setText(
            f"Read complete. Discovered {total} combos; {instantiable} appear M1/.MODEL instantiable. "
            "View Results for details.")

    def _finish_parser(self, ok):
        if not ok:
            self._parser_ready = False
            self._view_parsed_lib_btn.setEnabled(False)
            self._status.setText("Parser preflight failed.")
            self.gui._bsim_status_lbl.setStyleSheet("color: red")
            self.gui._bsim_status_lbl.setText("Failed")
            return
        combos, ini_path = _load_parser_success_combos(self._selected_bsim_path())
        self._status.setText(f"Parsing complete. {len(combos)} combos can enter fitting.")
        self._render_combos(combos)
        self._parser_ready = True
        self._view_parsed_lib_btn.setEnabled(bool(self._current_parser_wrapper_paths()))
        self.gui._bsim_status_lbl.setStyleSheet("color: green")
        self.gui._bsim_status_lbl.setText("OK")

    def _clear_combo_layout(self):
        self._combo_table.setRowCount(0)
        self._combo_checks = []
        self._combo_section.meta_label.setText("")
        self._combo_section.set_expanded(False)

    def _render_combos(self, combos):
        self._clear_combo_layout()
        grouped = {}
        for combo in combos:
            grouped.setdefault((combo["device"], combo.get("polarity", "")), []).append(combo)
        max_corner_text = max((str(combo.get("corner", "")) for combo in combos), key=len, default="")
        corner_width = max(72, self._combo_table.fontMetrics().horizontalAdvance(max_corner_text) + 48)
        ordered = sorted(grouped.keys(), key=lambda x: (0 if str(x[1]).upper() == "NMOS" else 1, len(x[0]), str(x[0]).upper()))
        self._combo_table.setRowCount(len(ordered))
        for row, (device, polarity) in enumerate(ordered):
            device_item = QTableWidgetItem(str(device))
            device_item.setTextAlignment(Qt.AlignCenter)
            device_item.setFlags(Qt.ItemIsEnabled)
            polarity_item = QTableWidgetItem(str(polarity))
            polarity_item.setTextAlignment(Qt.AlignCenter)
            polarity_item.setFlags(Qt.ItemIsEnabled)
            self._combo_table.setItem(row, 0, device_item)
            self._combo_table.setItem(row, 1, polarity_item)
            corner_panel = QWidget()
            corner_panel.setObjectName("CornerSelectorPanel")
            corner_grid = QGridLayout(corner_panel)
            corner_grid.setContentsMargins(8, 4, 8, 4)
            corner_grid.setHorizontalSpacing(12)
            corner_grid.setVerticalSpacing(4)
            row_combos = sorted(grouped[(device, polarity)], key=lambda x: x["corner"])
            for col, combo in enumerate(row_combos):
                cb = QCheckBox(combo["corner"])
                cb.setObjectName("CornerOptionCheckBox")
                cb.setFixedWidth(corner_width)
                cb.setToolTip(f"{combo['device']}/{combo['corner']}/{combo.get('polarity', '')}")
                cb.stateChanged.connect(lambda _state: self._update_combo_selection_state())
                corner_grid.addWidget(cb, 0, col)
                corner_grid.setColumnMinimumWidth(col, corner_width)
                self._combo_checks.append((cb, combo))
            corner_grid.setColumnStretch(len(row_combos), 1)
            self._combo_table.setCellWidget(row, 2, corner_panel)
            self._combo_table.setRowHeight(row, 46)
        self._combo_section.meta_label.setText(f"{len(combos)} combos")
        self._combo_section.set_expanded(bool(combos))
        self._fit_btn.setEnabled(False)

    def _selected_combos(self):
        return [combo for cb, combo in self._combo_checks if cb.isChecked()]

    def _update_combo_selection_state(self):
        selected_count = len(self._selected_combos())
        total_count = len(self._combo_checks)
        self._fit_btn.setEnabled(bool(selected_count))
        self._combo_section.meta_label.setText(f"{total_count} combos | chosen={selected_count}")

    def _start_fitting(self):
        selected = self._selected_combos()
        if not selected:
            QMessageBox.information(self, "No selection", "Select at least one combo to fit.")
            return
        previewed = FittingPreviewDialog.get_combos(self, selected)
        if previewed is None:
            return
        if not previewed:
            return
        self._fit_queue = list(previewed)
        self._fit_total = len(selected)
        self._fit_failed = False
        self._current_fit_combo = None
        self._set_progress(0, "Fitting")
        self._run_next_fit()

    def _run_next_fit(self):
        if not self._fit_queue:
            if self._fit_failed:
                self._status.setText("Fitting finished with failures. Check failed combo logs.")
                self.gui._bsim_status_lbl.setStyleSheet("color: red")
                self.gui._bsim_status_lbl.setText("Failed")
            else:
                self._status.setText("Fitting complete.")
                self.gui._bsim_status_lbl.setStyleSheet("color: green")
                self.gui._bsim_status_lbl.setText("OK")
            self._current_fit_combo = None
            self._set_progress(100, "Fitting")
            return
        combo = self._fit_queue.pop(0)
        self._current_fit_combo = combo
        done = self._fit_total - len(self._fit_queue)
        self._status.setText(f"Fitting {done}/{self._fit_total}: {combo['device']} {combo['corner']}")
        try:
            bsim = self._selected_bsim_path()
        except Exception as exc:
            self._append_log(str(exc))
            self._fit_failed = True
            QTimer.singleShot(0, self._run_next_fit)
            return
        args = ["--bsimlib", str(bsim), "--devices", combo["device"], combo["corner"]]
        fitting_range = combo.get("fitting_range") or {}
        if fitting_range:
            args.extend([
                "--fitting-lmin", _format_ini_float(fitting_range.get("Lmin")),
                "--fitting-lmax", _format_ini_float(fitting_range.get("Lmax")),
                "--fitting-wmin", _format_ini_float(fitting_range.get("Wmin")),
                "--fitting-wmax", _format_ini_float(fitting_range.get("Wmax")),
            ])
        self._run_converter("fitting", args, auto_confirm=True)

    def _fitting_failure_summary(self, device, corner):
        lines = [line.strip() for line in self._command_log.splitlines() if line.strip()]
        important = [
            line for line in lines
            if line.startswith("[ERR]")
            or "Fitting failed" in line
            or "Detailed fitting terminal output saved to:" in line
        ]
        if not important:
            important = lines[-8:]
        summary = "\n".join(important).strip()
        if not summary:
            summary = "The converter returned a failure status without additional output."
        return f"Fitting failed for {device} / {corner}.\n\n{summary}"

    def _finish_one_fit(self, ok):
        combo = self._current_fit_combo or {}
        device = str(combo.get("device", "unknown")).strip() or "unknown"
        corner = str(combo.get("corner", "unknown")).strip() or "unknown"
        completed = self._fit_total - len(self._fit_queue)
        if self._fit_total:
            self._set_progress(100 * completed / self._fit_total, "Fitting")
        if ok:
            self._refresh_results_table()
            self._results_section.set_expanded(True)
        else:
            self._fit_failed = True
            self._status.setText(f"Fitting failed for {device} / {corner}.")
            self.gui._bsim_status_lbl.setStyleSheet("color: red")
            self.gui._bsim_status_lbl.setText("Failed")
            self._refresh_results_table()
            self._results_section.set_expanded(True)
            message = QMessageBox(self)
            message.setIcon(QMessageBox.Critical)
            message.setWindowTitle("Fitting failed")
            message.setText(self._fitting_failure_summary(device, corner))
            if self._command_log:
                message.setDetailedText(self._command_log)
            message.exec()
        QTimer.singleShot(0, self._run_next_fit)

    def _finish_fittinglog(self, ok):
        if ok:
            for result in self._pending_clear_all_results:
                try:
                    _clear_combo_interface_entry(result["source"], result["device"], result["corner"])
                except Exception:
                    pass
            self._pending_clear_all_results = []
            self._clear_combo_layout()
        self._refresh_results_table()
        if ok:
            self._status.setText("Fitting logs and generated fitting artifacts cleared.")
            self.gui._bsim_status_lbl.setStyleSheet("color: green")
            self.gui._bsim_status_lbl.setText("OK")
        else:
            self._status.setText("Fitting log cleanup failed. Check command output.")
            self.gui._bsim_status_lbl.setStyleSheet("color: red")
            self.gui._bsim_status_lbl.setText("Failed")

    def _refresh_results_table(self):
        self._result_rows = _scan_fitting_results()
        # Persistent libraries are valid independently of disposable fitting logs.
        self._results_table.setRowCount(len(self._result_rows))
        for row, result in enumerate(self._result_rows):
            cb = QCheckBox()
            cb.setObjectName("ResultSelectCheckBox")
            cb.setToolTip("Select this result for cleanup.")
            cb.stateChanged.connect(lambda _state: self._update_clear_results_button_label())
            holder = QWidget()
            holder.setObjectName("CheckboxCell")
            holder_layout = QHBoxLayout(holder)
            holder_layout.setContentsMargins(0, 0, 0, 0)
            holder_layout.addWidget(cb, 0, Qt.AlignCenter)
            self._results_table.setCellWidget(row, 0, holder)
            combo_item = QTableWidgetItem(str(result["combo"]))
            state_item = QTableWidgetItem(str(result.get("state", "unknown")).upper())
            source_item = QTableWidgetItem(str(result["source"]))
            ini_item = QTableWidgetItem(_display_path(result["ini_path"]))
            generated = datetime.fromtimestamp(float(result["generated"])).strftime("%Y-%m-%d %H:%M")
            time_item = QTableWidgetItem(generated)
            folder_item = QTableWidgetItem(_display_path(result["folder"]))
            for item in (combo_item, state_item, source_item, ini_item, time_item, folder_item):
                item.setFlags(Qt.ItemIsEnabled)
            self._results_table.setItem(row, 1, combo_item)
            self._results_table.setItem(row, 2, state_item)
            self._results_table.setItem(row, 3, source_item)
            self._results_table.setItem(row, 4, ini_item)
            self._results_table.setItem(row, 5, time_item)
            self._results_table.setItem(row, 6, folder_item)
            self._results_table.setRowHeight(row, 34)
        self._results_section.meta_label.setText(f"{len(self._result_rows)} stored")
        self._update_clear_results_button_label()
        self._results_section.refresh_height()

    def _update_clear_results_button_label(self):
        label = "Clear selected" if self._selected_result_rows() else "Clear all"
        self._clear_results_btn.setText(label)

    def _selected_result_rows(self):
        selected = []
        for row, result in enumerate(self._result_rows):
            holder = self._results_table.cellWidget(row, 0)
            cb = holder.findChild(QCheckBox) if holder is not None else None
            if cb is not None and cb.isChecked():
                selected.append(result)
        return selected

    def _open_results_context_menu(self, pos):
        row = self._results_table.rowAt(pos.y())
        if row < 0 or row >= len(self._result_rows):
            return
        result = self._result_rows[row]
        menu = QMenu(self)
        view_data_action = QAction("View fitting data", self)
        view_data_action.setEnabled(bool(result.get("fitted_data")))
        view_data_action.triggered.connect(lambda _checked=False, path=result["fitted_data"]: _open_local_path(path))
        menu.addAction(view_data_action)
        view_lib_action = QAction("View output lib", self)
        view_lib_action.setEnabled(bool(result.get("lib_copy")))
        view_lib_action.triggered.connect(lambda _checked=False, path=result["lib_copy"]: _open_local_path(path))
        menu.addAction(view_lib_action)
        view_graph_action = QAction("View fitting graph", self)
        view_graph_action.setEnabled(bool(result.get("fitting_graph")))
        view_graph_action.triggered.connect(lambda _checked=False, path=result["fitting_graph"]: _open_local_path(path))
        menu.addAction(view_graph_action)
        view_failure_action = QAction("View failure info", self)
        view_failure_action.setEnabled(str(result.get("state", "")).lower() == "failure")
        view_failure_action.triggered.connect(lambda _checked=False, item=result: self._show_failure_info(item))
        menu.addAction(view_failure_action)
        view_ini_action = QAction("View ini file", self)
        view_ini_action.triggered.connect(
            lambda _checked=False, item=result: _show_ini_device_info(
                self,
                item["ini_path"],
                item["device"],
                item["corner"],
            )
        )
        menu.addAction(view_ini_action)
        menu.exec(self._results_table.viewport().mapToGlobal(pos))

    def _show_failure_info(self, result):
        reason = str(result.get("failure_reason", "") or "No failure reason was recorded.").strip()
        message = QMessageBox(self)
        message.setIcon(QMessageBox.Critical)
        message.setWindowTitle("Fitting failure")
        message.setText(f"{result.get('combo', 'Combo')} failed.\n\n{reason}")
        detail_parts = []
        status_path = result.get("status_path")
        if status_path:
            try:
                detail_parts.append(Path(status_path).read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pass
        terminal_path = result.get("terminal_output")
        if terminal_path:
            try:
                detail_parts.append(Path(terminal_path).read_text(encoding="utf-8", errors="replace"))
            except Exception:
                pass
        if detail_parts:
            message.setDetailedText("\n\n".join(detail_parts))
        message.exec()

    def _clear_selected_results(self):
        selected = self._selected_result_rows()
        if not selected:
            if not self._result_rows:
                QMessageBox.information(self, "Fitting results", "No fitting results are stored.")
                return
            answer = QMessageBox.warning(
                self,
                "Clear all fitting results",
                "No specific result is selected. Clear all fitting logs, generated fitting artifacts, caches, and wrapper/cache files?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if answer != QMessageBox.Yes:
                return
            self._pending_clear_all_results = list(self._result_rows)
            self._run_converter("fittinglog", ["--fittinglog"], auto_confirm=True)
            return
        answer = QMessageBox.question(
            self,
            "Clear fitting results",
            f"Clear {len(selected)} selected fitting result(s), including matching EKV libraries and interface entries?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        failed = []
        for result in selected:
            try:
                _clear_combo_interface_entry(result["source"], result["device"], result["corner"])
                folder = Path(result["folder"])
                if folder.exists():
                    shutil.rmtree(folder)
            except Exception as exc:
                failed.append((result["combo"], str(exc)))
        self._refresh_results_table()
        if failed:
            QMessageBox.warning(self, "Fitting results", f"Some results could not be cleared: {failed}")


class _StandaloneGuiStub(QWidget):
    def __init__(self):
        super().__init__()
        self._bsim_status_lbl = QLabel("")


def main():
    app = QApplication.instance() or QApplication(sys.argv)
    _align_with_host_theme(app)
    stub = _StandaloneGuiStub()
    window = BSIMEKVFittingWindow(stub)
    window.finished.connect(app.quit)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
