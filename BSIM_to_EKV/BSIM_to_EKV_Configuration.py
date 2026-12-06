from GUI.runtime.paths import APP_ROOT, CONFIG, ROOT, RUNTIME, bootstrap
bootstrap()
import os
import ctypes
import json
import hashlib
import re
import shlex
import shutil
import sys
import configparser
from contextlib import contextmanager
from pathlib import Path

try:
    import SLiCAP as sl
except Exception:
    # Allow config-only operations/tests to run even if SLiCAP is unavailable.
    class _FallbackIni:
        ngspice = "ngspice"
        disp = 0

    class _FallbackSliCAP:
        ini = _FallbackIni()

    sl = _FallbackSliCAP()


SCRIPT_DIR = ROOT
EKV_BSIM_INI_FILE = CONFIG


def _load_project_ini():
    parser = configparser.ConfigParser(interpolation=None)
    if not EKV_BSIM_INI_FILE.exists():
        raise FileNotFoundError(
            f"Missing project configuration file: {EKV_BSIM_INI_FILE}. "
            "Create EKV_BSIM.ini before running BSIM->EKV tools."
        )
    parser.read(EKV_BSIM_INI_FILE, encoding="utf-8")
    return parser


_INI = _load_project_ini()


def _ini_str(section, key, fallback=None):
    if _INI.has_option(section, key):
        return _INI.get(section, key).strip()
    return fallback


def _ini_int(section, key, fallback=None):
    value = _ini_str(section, key, None)
    if value is None:
        return int(fallback) if fallback is not None else None
    return int(value)


def _ini_float(section, key, fallback=None):
    value = _ini_str(section, key, None)
    if value is None:
        return float(fallback) if fallback is not None else None
    return float(value)


def _ini_optional_float(section, key, fallback=None):
    value = _ini_str(section, key, None)
    if value is None or value == "":
        return float(fallback) if fallback is not None else None
    return float(value)


def _ini_bool(section, key, fallback=None):
    value = _ini_str(section, key, None)
    if value is None:
        return bool(fallback) if fallback is not None else None
    lowered = value.strip().lower()
    if lowered in ("1", "true", "yes", "on"):
        return True
    if lowered in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean value in [{section}] {key}: {value!r}")


def _ini_csv(section, key, fallback=""):
    raw = _ini_str(section, key, fallback) or ""
    return [item.strip() for item in raw.split(",") if item.strip()]


def _ini_float_list(section, key, fallback_csv="", expected_len=None):
    raw = _ini_str(section, key, fallback_csv) or ""
    values = [float(item.strip()) for item in raw.split(",") if item.strip()]
    if expected_len is not None and len(values) != int(expected_len):
        raise ValueError(
            f"Invalid float-list length in [{section}] {key}: "
            f"expected {expected_len}, got {len(values)} ({values})"
        )
    return values


def normalize_user_path_text(path_like):
    text = str(path_like).strip().strip('"').strip("'")
    return text.replace("\\", "/")


def user_path(path_like):
    return Path(normalize_user_path_text(path_like))


def _resolve_from_script(path_like):
    path = user_path(path_like)
    return path if path.is_absolute() else SCRIPT_DIR.joinpath(path).resolve()


PROJECT_ROOT = _resolve_from_script(_ini_str("paths", "project_root", "."))


def _resolve_from_project(path_like):
    path = user_path(path_like)
    return path if path.is_absolute() else PROJECT_ROOT.joinpath(path).resolve()


def format_display_path(path_like, base_dir=None):
    """
    Render path for user-facing logs:
    - short path relative to project root when possible
    - absolute path when outside project root or cannot relativize
    """
    text = str(path_like).strip()
    if not text:
        return text

    root = Path(base_dir).resolve() if base_dir else PROJECT_ROOT.resolve()
    token = normalize_user_path_text(text)
    path = Path(token)

    try:
        resolved = path.resolve() if path.is_absolute() else root.joinpath(path).resolve()
    except Exception:
        return text.replace("/", "\\")

    try:
        return str(resolved.relative_to(root)).replace("/", "\\")
    except Exception:
        return str(resolved).replace("/", "\\")


def format_persisted_path(path_like, base_dir=None):
    """
    Render paths for persisted config values.

    Repo-local paths are stored as POSIX-style relative specs so the same
    EKV_BSIM.ini value remains readable on Windows and Linux. External paths
    keep their absolute location because the project cannot make them relative.
    """
    text = str(path_like).strip()
    if not text:
        return text

    root = Path(base_dir).resolve() if base_dir else PROJECT_ROOT.resolve()
    path = Path(normalize_user_path_text(text))

    try:
        resolved = path.resolve() if path.is_absolute() else root.joinpath(path).resolve()
    except Exception:
        return normalize_user_path_text(text)

    try:
        return resolved.relative_to(root).as_posix()
    except Exception:
        return resolved.as_posix()


ROOT_CIR_DIR = _resolve_from_project(_ini_str("paths", "root_cir_dir", "SLiCAP/cir"))
ROOT_LIB_DIR = _resolve_from_project(_ini_str("paths", "root_lib_dir", "lib"))
BSIM_LIB_DIR = _resolve_from_project(_ini_str("paths", "bsim_lib_dir", "lib/BSIM"))
EKV_LIB_DIR = _resolve_from_project(_ini_str("paths", "ekv_lib_dir", "lib/EKV"))
SPICE_LIB_DIR = _resolve_from_project(_ini_str("paths", "spice_lib_dir", "lib/SPICE"))
WRAPPER_LIB_DIR = _resolve_from_project(_ini_str("paths", "wrapper_lib_dir", "lib/Wrappers"))
FITTING_WORK_DIR = _resolve_from_project(_ini_str("paths", "fitting_work_dir", "SLiCAP/fitting/Log"))
FITTING_LOG_DIR = _resolve_from_project(_ini_str("paths", "fitting_log_dir", "SLiCAP/fitting/Results"))
FITTING_TEMPLATE_DIR = APP_ROOT / "BSIM_to_EKV" / "templates"
FITTING_MOS_I_TEMPLATE_FILE = FITTING_TEMPLATE_DIR.joinpath("MOS_OP_I.cir")
FITTING_MOS_V_TEMPLATE_FILE = FITTING_TEMPLATE_DIR.joinpath("MOS_OP_V.cir")
FITTING_WORK_MOS_I_FILE = FITTING_WORK_DIR.joinpath("MOS_OP_I.cir")
FITTING_WORK_MOS_V_FILE = FITTING_WORK_DIR.joinpath("MOS_OP_V.cir")
NOISE_LIB_DIR = _resolve_from_project(_ini_str("paths", "noise_lib_dir", "lib/EKV"))

FALLBACK_BSIM_INPUT = _ini_str("paths", "fallback_bsim_input", r"lib\BSIM\cr018gpii_v1d0.l")
EMBEDDED_TEMPLATE_EKV_LIB_SPEC = "__embedded_ekv_template__"
DEFAULT_TEMPLATE_EKV_LIB = EMBEDDED_TEMPLATE_EKV_LIB_SPEC
EMBEDDED_TEMPLATE_EKV_LIB_TEXT = r'''"SLiCAP CMOS library compatible with log108.l"

* CMOS technology parameters for EKV models (SI units)
* Manual fit to "nch" and "pch" devices in BSIM 3.2 log018.l
* Good match on gm(ID) fT(ID) and noise 
* over a wide current range and geometry range
********************************************************

.param
+ TOX_N        = 4.2n  ; oxide thickness [m]
+ Vth_N        = 0.43  ; threshold voltage [V]
+ N_s_N        = 1.4   ; substrate factor [-]
+ Theta_N      = 0.45 ; vertical field mobility reduction coefficient [1/V]
+ E_CRIT_N     = 8.8M; lateral field strength for velocity saturation [V/m]
+ u_0_N        = 70m   ; zero field carrier mobility [m^2/V/s]
+ CGSO_N       = 300p  ; gate-source and gate-drain overlap capacitance [F/m]
+ CJB0_N       = 1m    ; source/bulk drain/bulk capacitance [F/m^2]
+ LDS_N        = 180n  ; length of drain and source [m]
+ KF_N         = 1e-26 ; flicker noise (1/f noise) coefficient, zero for f_ell=0 [C/m^2]
+ AF_N         = 0.82  ; flicker noise exponent [-]
+ V_KF_N       = 2     ; flicker noise voltage dependency factor [V]
+ KF_EXP_N     = 2     ; exponent applied to EKV flicker gain term [-]
+ NoC_N        = 1     ; thermal noise correction factor [-]
+ beta_1_N     = 0.8   ; smoothing exponent for V_GS transition shaping [-]
+ VAL_N        = 65M   ; Early voltage per unit of length [V/m]
+ DVTDIBL_N    = -0.024; dVth/dVDS
+ DVTIDBLEXP_N = 0.75   ; exponent of dVth/dVDS
+ L_min_N      = 180n  ; minimum channel length
+ C_OX_N       = {epsilon_0 * epsilon_SiO2 / TOX_N}; oxide capacitance per unit of area [F/m^2]
+ I_0_N        = {2*N_s_N*u_0_N*C_OX_N*U_T^2}  ; technology current [A]

.param
+ TOX_P        = 4.1n      ; oxide thickness [m]
+ Vth_P        = 0.425  ; threshold voltage [V]
+ N_s_P        = 1.35    ; substrate factor [-]
+ Theta_P      = 0.47    ; vertical field mobility reduction factor [1/V]
+ E_CRIT_P     = 1G      ; lateral field strength for velocity saturation [V/m]
+ u_0_P        = 10m     ; zero field carrier mobility [m^2/V/s]
+ CGSO_P       = 350p    ; gate-source and gate-drain overlap capacitance [F/m]
+ CJB0_P       = 1m      ; source/bulk drain/bulk capacitance [F/m^2]
+ LDS_P        = 180n    ; length of drain and source [m]
+ KF_P         = 3.2e-28 ; flicker noise (1/f noise) coefficient, zero for f_ell=0 [C^2/m^2]
+ AF_P         = 1.25    ; flicker noise exponent [-]
+ V_KF_P       = 0.2     ; flicker noise voltage dependency factor [V]
+ KF_EXP_P     = 2       ; exponent applied to EKV flicker gain term [-]
+ NoC_P        = 1       ; thermal noise correction factor [-]
+ beta_1_P     = 1       ; smoothing exponent for V_GS transition shaping [-]
+ VAL_P        = 150M   ; Early voltage per unit of length [V/m]
+ DVTDIBL_P    = -0.02  ; dVth/dVDS
+ DVTIDBLEXP_P = 0.8     ; exponent of dVth/dVDS
+ L_min_P      = 180n    ; minimum channel length
+ C_OX_P       = {epsilon_0 * epsilon_SiO2 / TOX_P}; oxide capacitance per unit of area [F/m^2]
+ I_0_P        = {2*N_s_P*u_0_P*C_OX_P*U_T^2} ; technology current [A]

* Semiconductor subcircuit models EKV
*************************************
.subckt noisy_nullor_nch outP outN inP inN ID={ID} IG={IG} W={W} L={L}
* Nullor with input noise sources
* NMOS intrinsic noise sources, gate resistance should be added externally
* CMOS N device noise sources: copy and modify this model for other devices
N1 outP outN int inN N
V3 inP 2 V value=0                                       ; transfer probe (no noise)
V1 2 1 V value=0 noise={chi*K_F/(C_OX_N*c_iss*f^AF_N)} ; flicker noise
V2 1 int V value=0 noise={4*k*T*N_s_N*Gamma/g_m}       ; channel noise
G1 int inN 1 int G value={s*c_iss}                       ; correlated channel noise current
G2 int inN 2 1 G value={s*c_iss}                         ; correlated flicker noise current
I1 inP inN I value=0                                     ; gate shot noise = 0
.param
* device equations MKV model saturated region
+ Gamma   = {NoC_N*(1/2 + 2/3*IC)/(1+IC)}
+ IC_CRIT = {1/((4*N_s_N*U_T)*(Theta_N+1/L/E_CRIT_N))^2}
+ g_m     = {ID/(N_s_N*U_T*sqrt(IC_g+0.5*sqrt(IC_g)+1))}
+ c_gs    = {(2-x)/3*W*L*C_OX_N + CGSO_N*W}
+ c_dg    = {CGSO_N*W}
+ c_gb    = {W*L*C_OX_N*(1+x)*(N_s_N-1)/N_s_N/3}
+ f_T     = {g_m/2/pi/c_iss}
+ c_iss   = {c_gs+c_dg+c_gb}
+ IC      = {ID*L/W/I_0_N}
+ IC_g    = {IC*(1+(IC/IC_CRIT))}
+ IC_v    = {IC*(1+(IC/4/IC_CRIT)^beta_1_N)^(1/beta_1_N)}
+ V_GS    = {2*N_s_N*U_T*ln(exp(sqrt(IC_v))-1) + Vth_N}
+ K_F     = {KF_N*(1+2*N_s_N*U_T*sqrt(IC)/V_KF_N)^KF_EXP_N}
+ x       = {(sqrt(IC + 0.25) + 1.5)/(sqrt(IC + 0.25) + 0.5)^2}
+ chi     = {(2-x)/3 + (1+x)*(N_s_N-1)/N_s_N/3}
.ends

.subckt noisy_nullor_pch outP outN inP inN ID={ID} IG={IG} W={W} L={L}
* Nullor with input noise sources 
* PMOS intrinsic noise sources, gate resistance should be added externally
* CMOS P device noise sources: copy and modify this model for other devices
N1 outP outN int inN N
V3 inP 2 V value=0                                       ; transfer probe (no noise)
V1 2 1 V value=0 noise={chi*K_F/(C_OX_P*c_iss*f^AF_P)} ; flicker noise
V2 1 int V value=0 noise={4*k*T*N_s_P*Gamma/g_m}       ; channel noise
G1 int inN 1 int G value={s*c_iss}                       ; correlated channel noise current
G2 int inN 2 1 G value={s*c_iss}                         ; correlated flicker noise current
I1 inP inN I value=0                                     ; gate shot noise = 0
.param
* device equations MKV model saturated region
+ Gamma   = {NoC_P*(1/2 + 2/3*IC)/(1+IC)}
+ IC_CRIT = {1/((4*N_s_P*U_T)*(Theta_P+1/L/E_CRIT_P))^2}
+ g_m     = {ID/(N_s_P*U_T*sqrt(IC_g+0.5*sqrt(IC_g)+1))}
+ c_gs    = {(2-x)/3*W*L*C_OX_P + CGSO_P*W}
+ c_dg    = {CGSO_P*W}
+ c_gb    = {W*L*C_OX_P*(1+x)*(N_s_P-1)/N_s_P/3}
+ f_T     = {g_m/2/pi/c_iss}
+ c_iss   = {c_gs+c_dg+c_gb}
+ IC      = {ID*L/W/I_0_P}
+ IC_g    = {IC*(1+(IC/IC_CRIT))}
+ IC_v    = {IC*(1+(IC/4/IC_CRIT)^beta_1_P)^(1/beta_1_P)}
+ V_GS    = {2*N_s_P*U_T*ln(exp(sqrt(IC_v))-1)+Vth_P}
+ K_F     = {KF_P*(1+2*N_s_P*U_T*sqrt(IC)/V_KF_P)^KF_EXP_P}
+ x       = {(sqrt(IC + 0.25) + 1.5)/(sqrt(IC + 0.25) + 0.5)^2}
+ chi     = {(2-x)/3 + (1+x)*(N_s_P-1)/N_s_P/3}
.ends

.end
'''


def _is_embedded_template_spec(template_lib):
    text = normalize_user_path_text(template_lib)
    text = text.strip().strip('"').strip("'").replace("\\", "/")
    return text == EMBEDDED_TEMPLATE_EKV_LIB_SPEC


def read_template_ekv_lib_text(template_lib=DEFAULT_TEMPLATE_EKV_LIB):
    if _is_embedded_template_spec(template_lib):
        return EMBEDDED_TEMPLATE_EKV_LIB_TEXT.rstrip() + "\n"
    path = _resolve_from_project(template_lib)
    return path.read_text(encoding="utf-8", errors="ignore")


def template_ekv_lib_signature_id(template_lib=DEFAULT_TEMPLATE_EKV_LIB):
    if _is_embedded_template_spec(template_lib):
        digest = hashlib.sha256(
            read_template_ekv_lib_text(template_lib).encode("utf-8")
        ).hexdigest()
        return f"{EMBEDDED_TEMPLATE_EKV_LIB_SPEC}:sha256={digest}"
    return _resolve_from_project(template_lib)


FITTING_CONTROLS = {
    "stage1_n_gen": _ini_int("fitting_controls", "stage1_n_gen", 2),
    "stage2_n_gen": _ini_int("fitting_controls", "stage2_n_gen", 2),
    "noise_n_gen": _ini_int("fitting_controls", "noise_n_gen", 2),
    "grid_num": _ini_int("fitting_controls", "grid_num", 1),
}

FITTING_CFG_SECTION = "Fitting_cfg_gm_noise"

FITTING_CFG = {
    "gm": {
        "Lmin": _ini_optional_float(FITTING_CFG_SECTION, "fitting_lmin", None),
        "Lmax": _ini_optional_float(FITTING_CFG_SECTION, "fitting_lmax", None),
        "Wmin": _ini_optional_float(FITTING_CFG_SECTION, "fitting_wmin", None),
        "Wmax": _ini_optional_float(FITTING_CFG_SECTION, "fitting_wmax", None),
        "wl_ratio_min": _ini_float(FITTING_CFG_SECTION, "wl_ratio_min", 1.0),
        "Npts": _ini_int(FITTING_CFG_SECTION, "npts", 50),
    },
    "noise": {
        "Lmin": _ini_optional_float(FITTING_CFG_SECTION, "fitting_lmin", None),
        "Lmax": _ini_optional_float(FITTING_CFG_SECTION, "fitting_lmax", None),
        "Wmin": _ini_optional_float(FITTING_CFG_SECTION, "fitting_wmin", None),
        "Wmax": _ini_optional_float(FITTING_CFG_SECTION, "fitting_wmax", None),
        "wl_ratio_min": _ini_float(FITTING_CFG_SECTION, "wl_ratio_min", 1.0),
        "Npts_ID": _ini_int(FITTING_CFG_SECTION, "npts_id", 4),
        "fmin": _ini_float(FITTING_CFG_SECTION, "fmin", 0.01),
    },
    "fitting_range": {
        "Lmin": _ini_optional_float(FITTING_CFG_SECTION, "fitting_lmin", None),
        "Lmax": _ini_optional_float(FITTING_CFG_SECTION, "fitting_lmax", None),
        "Wmin": _ini_optional_float(FITTING_CFG_SECTION, "fitting_wmin", None),
        "Wmax": _ini_optional_float(FITTING_CFG_SECTION, "fitting_wmax", None),
    },
    "bounds": {
        # Stage1 (gm primary; vgs for tie-break/diagnostic) bounds for MultiDimensionEKVFittingProblem.
        # Order: [Theta, u_0, E_CRIT, N_s, Vth] (+ beta_1 when enabled)
        "stage1": {
            "nch": {
                "no_beta": {
                    "xl": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_nch_no_beta_xl",
                        "0.2,1e-3,1e6,1.20,0.4",
                        expected_len=5,
                    ),
                    "xu": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_nch_no_beta_xu",
                        "0.5,2e-1,20e6,1.6,0.5",
                        expected_len=5,
                    ),
                },
                "with_beta": {
                    "xl": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_nch_with_beta_xl",
                        "0.2,1e-3,1e6,1.20,0.4,0.5",
                        expected_len=6,
                    ),
                    "xu": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_nch_with_beta_xu",
                        "0.5,2e-1,20e6,1.6,0.5,1.5",
                        expected_len=6,
                    ),
                },
            },
            "pch": {
                "no_beta": {
                    "xl": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_pch_no_beta_xl",
                        "0.2,1e-4,2e6,1.20,-0.6",
                        expected_len=5,
                    ),
                    "xu": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_pch_no_beta_xu",
                        "0.5,1e-1,40e6,1.6,-0.4",
                        expected_len=5,
                    ),
                },
                "with_beta": {
                    "xl": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_pch_with_beta_xl",
                        "0.1,1e-4,1e6,1.20,-0.6,0.5",
                        expected_len=6,
                    ),
                    "xu": _ini_float_list(
                        FITTING_CFG_SECTION,
                        "stage1_bounds_pch_with_beta_xu",
                        "0.5,1e-1,40e6,1.6,-0.3,1.5",
                        expected_len=6,
                    ),
                },
            },
        },
        # Stage2 (ciss) bounds for CissFittingProblem.
        # Order: [CGSO]; C_OX is fixed by TOX and gate-bulk overlap is omitted.
        "stage2_ciss": {
            "xl": _ini_float_list(
                FITTING_CFG_SECTION,
                "stage2_ciss_bounds_xl",
                "1e-12",
                expected_len=1,
            ),
            "xu": _ini_float_list(
                FITTING_CFG_SECTION,
                "stage2_ciss_bounds_xu",
                "1e-9",
                expected_len=1,
            ),
        },
        # Stage3 (noise flicker) bounds for fit_flicker_noise differential evolution.
        # Order: [KF_base, AF, V_KF]
        "noise_flicker": {
            "xl": _ini_float_list(
                FITTING_CFG_SECTION,
                "noise_flicker_bounds_xl",
                "1e-27,0.1,0.1",
                expected_len=3,
            ),
            "xu": _ini_float_list(
                FITTING_CFG_SECTION,
                "noise_flicker_bounds_xu",
                "1e-22,2.0,10.0",
                expected_len=3,
            ),
        },
    },
}

q = _ini_float("physical_constants", "q", 1.60217662e-19)
c = _ini_float("physical_constants", "c", 2.99792458e8)
mu_0 = _ini_float("physical_constants", "mu_0", 4 * 3.141592653589793 * 1e-7)
epsilon_sio2 = _ini_float("physical_constants", "epsilon_sio2", 3.9)
k = _ini_float("physical_constants", "k", 1.38064852e-23)
t = _ini_float("physical_constants", "t", 300.0)
epsilon_0 = _ini_float("physical_constants", "epsilon_0", 1 / (mu_0 * c**2))
ut = _ini_float("physical_constants", "ut", k * t / q)

PHYSICAL_CONSTANTS = {
    "q": q,
    "c": c,
    "mu_0": mu_0,
    "epsilon_sio2": epsilon_sio2,
    "k": k,
    "t": t,
    "epsilon_0": epsilon_0,
    "ut": ut,
    "U_T": ut,
    "Ut": ut,
}

NOISE_EXTRACTION_CFG = {
    "id_min_threshold": _ini_float(FITTING_CFG_SECTION, "id_min_threshold", 1e-15),
    "fmax_divisor": _ini_float(FITTING_CFG_SECTION, "fmax_divisor", 5.0),
    "fmax_clip_min": _ini_float(FITTING_CFG_SECTION, "fmax_clip_min", 1e5),
    "fmax_clip_max": _ini_float(FITTING_CFG_SECTION, "fmax_clip_max", 10e9),
    "num_dec": _ini_int(FITTING_CFG_SECTION, "num_dec", 10),
    "flicker_thermal_tol": _ini_float(FITTING_CFG_SECTION, "flicker_thermal_tol", 0.1),
    "flicker_window_min_points": _ini_int(FITTING_CFG_SECTION, "flicker_window_min_points", 5),
    "flicker_window_min_decades": _ini_float(FITTING_CFG_SECTION, "flicker_window_min_decades", 0.5),
    "thermal_noc_enable": _ini_bool(FITTING_CFG_SECTION, "thermal_noc_enable", True),
    "thermal_noc_default": _ini_float(FITTING_CFG_SECTION, "thermal_noc_default", 1.0),
    "thermal_noc_min": _ini_float(FITTING_CFG_SECTION, "thermal_noc_min", 0.7),
    "thermal_noc_max": _ini_float(FITTING_CFG_SECTION, "thermal_noc_max", 1.3),
    "residual_valid_min_points": _ini_int(FITTING_CFG_SECTION, "residual_valid_min_points", 3),
    "residual_valid_min_ratio": _ini_float(FITTING_CFG_SECTION, "residual_valid_min_ratio", 0.7),
}

if not _INI.has_option("get_ngspice_result", "vgs_start"):
    raise KeyError(
        "Missing required key [get_ngspice_result] vgs_start in EKV_BSIM.ini. "
        "This version uses explicit VGS range keys."
    )
if not _INI.has_option("get_ngspice_result", "vgs_stop"):
    raise KeyError(
        "Missing required key [get_ngspice_result] vgs_stop in EKV_BSIM.ini. "
        "This version uses explicit VGS range keys."
    )
if not _INI.has_option("get_ngspice_result", "vds"):
    raise KeyError(
        "Missing required key [get_ngspice_result] vds in EKV_BSIM.ini. "
        "This version removed vd."
    )
if not _INI.has_option("get_ngspice_result", "vbs"):
    raise KeyError(
        "Missing required key [get_ngspice_result] vbs in EKV_BSIM.ini. "
        "This version removed vb."
    )

NGSPICE_OP_CFG = {
    "refdes": _ini_str("get_ngspice_result", "refdes", "M1"),
    "m": _ini_int("get_ngspice_result", "m", 1),
    "vdd": _ini_float("get_ngspice_result", "vdd", 1.8),
    "vgs_start": _ini_float("get_ngspice_result", "vgs_start"),
    "vgs_stop": _ini_float("get_ngspice_result", "vgs_stop"),
    "vs": _ini_float("get_ngspice_result", "vs", 0.0),
    "vds": _ini_float("get_ngspice_result", "vds"),
    "vbs": _ini_float("get_ngspice_result", "vbs"),
    "freq_in": _ini_float("get_ngspice_result", "freq_in", 1e5),
    "probe_default_w": _ini_float("get_ngspice_result", "probe_default_w", 5e-6),
    "probe_default_l": _ini_float("get_ngspice_result", "probe_default_l", 1.5e-6),
}

OPTIMIZER_CFG = {
    "stage1": {
        "pop_size": _ini_int("Fitting_cfg_gm_noise", "pop_size", 150),
        "n_offsprings": _ini_int("Fitting_cfg_gm_noise", "n_offsprings", 45),
        "crossover_prob": _ini_float("Fitting_cfg_gm_noise", "crossover_prob", 0.9),
        "sbx_eta": _ini_float("Fitting_cfg_gm_noise", "sbx_eta", 15),
        "pm_eta": _ini_float("Fitting_cfg_gm_noise", "pm_eta", 20),
        "seed": _ini_int("Fitting_cfg_gm_noise", "seed", 1),
        "obj_weights": _ini_float_list(
            "Fitting_cfg_gm_noise",
            "stage1_obj_weights",
            "10,1",
            expected_len=2,
        ),
        "tiebreak_enable": _ini_bool("Fitting_cfg_gm_noise", "stage1_tiebreak_enable", True),
        "tiebreak_rel_tol": _ini_float("Fitting_cfg_gm_noise", "stage1_tiebreak_rel_tol", 0.02),
        "tiebreak_top_k": _ini_int("Fitting_cfg_gm_noise", "stage1_tiebreak_top_k", 5),
        "tiebreak_vgs_error_mode": _ini_str(
            "Fitting_cfg_gm_noise",
            "stage1_tiebreak_vgs_error_mode",
            "abs",
        ).strip().lower(),
        "tiebreak_rel_eps": _ini_float("Fitting_cfg_gm_noise", "stage1_tiebreak_rel_eps", 1e-3),
    },
    "stage2": {
        "pop_size": _ini_int("Fitting_cfg_gm_noise", "pop_size", 150),
        "crossover_prob": _ini_float("Fitting_cfg_gm_noise", "crossover_prob", 0.9),
        "sbx_eta": _ini_float("Fitting_cfg_gm_noise", "sbx_eta", 15),
        "pm_eta": _ini_float("Fitting_cfg_gm_noise", "pm_eta", 20),
        "seed": _ini_int("Fitting_cfg_gm_noise", "seed", 1),
    },
}

CORNER_PRIORITY = tuple(_ini_csv("Fitting_cfg_gm_noise", "corner_priority_order", "TT,FF,SS,SF,FS"))


_SPICE_SUFFIX_FACTORS = {
    "T": 1e12,
    "G": 1e9,
    "MEG": 1e6,
    "K": 1e3,
    "M": 1e6,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
}


def _parse_spice_scalar(value_text):
    text = str(value_text).strip().strip('"').strip("'")
    if not text:
        raise ValueError("Empty SPICE scalar.")
    try:
        return float(text)
    except ValueError:
        match = re.fullmatch(
            r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([A-Za-z]+)",
            text,
        )
        if match is None:
            raise ValueError(f"Unsupported SPICE scalar: {value_text!r}")
        base = float(match.group(1))
        suffix = match.group(2)
        factor = _SPICE_SUFFIX_FACTORS.get(suffix)
        if factor is None:
            factor = _SPICE_SUFFIX_FACTORS.get(suffix.upper())
        if factor is None:
            raise ValueError(f"Unsupported SPICE suffix in scalar: {value_text!r}")
        return base * factor


def _read_template_param_value(template_path, param_name):
    text = read_template_ekv_lib_text(template_path)
    pattern = re.compile(
        rf"(?im)^\s*\+\s*{re.escape(param_name)}\s*=\s*([^;\r\n]+)"
    )
    match = pattern.search(text)
    if match is None:
        raise KeyError(f"Parameter {param_name} not found in template EKV lib.")
    return _parse_spice_scalar(match.group(1).strip())


def _load_template_polarity_defaults(template_lib=DEFAULT_TEMPLATE_EKV_LIB):
    def _read_optional(param_name, default):
        try:
            return _read_template_param_value(template_lib, param_name)
        except KeyError:
            return default
    return {
        "NMOS": {
            "CJB0": _read_template_param_value(template_lib, "CJB0_N"),
            "LDS": _read_template_param_value(template_lib, "LDS_N"),
            "KF": _read_template_param_value(template_lib, "KF_N"),
            "AF": _read_template_param_value(template_lib, "AF_N"),
            "V_KF": _read_template_param_value(template_lib, "V_KF_N"),
            "KF_EXP": _read_optional("KF_EXP_N", 2.0),
            "BETA": _read_optional("BETA_N", 0.8),
        },
        "PMOS": {
            "CJB0": _read_template_param_value(template_lib, "CJB0_P"),
            "LDS": _read_template_param_value(template_lib, "LDS_P"),
            "KF": _read_template_param_value(template_lib, "KF_P"),
            "AF": _read_template_param_value(template_lib, "AF_P"),
            "V_KF": _read_template_param_value(template_lib, "V_KF_P"),
            "KF_EXP": _read_optional("KF_EXP_P", 2.0),
            "BETA": _read_optional("BETA_P", 1.0),
        },
    }


POLARITY_DEFAULTS = _load_template_polarity_defaults()

NGSPICE_COMMAND_DEFAULT = _ini_str("paths", "ngspice_command_default", "ngspice")
NGSPICE_PREFERRED_SLICAP_INI = _ini_str("paths", "ngspice_preferred_slicap_ini", "")
NGSPICE_SEARCH_PRUNE_DIRS = set(
    _ini_csv(
        "paths",
        "ngspice_search_prune_dirs",
        "$Recycle.Bin,System Volume Information,Windows,Recovery,PerfLogs,.git,__pycache__",
    )
)


def _prefer_console_ngspice(exe_path):
    """
    Prefer the console ngspice executable when it is installed next to the GUI
    executable. The GUI build can show modal error dialogs on Windows fatal
    errors, which blocks automated parser probes.
    """
    if not exe_path:
        return exe_path
    cand = Path(str(exe_path).strip().strip('"').strip("'"))
    if cand.name.lower() != "ngspice.exe":
        return str(cand)
    console = cand.with_name("ngspice_con.exe")
    if console.exists():
        return str(console)
    return str(cand)


def _resolve_ngspice_exe():
    from GUI.runtime.simulator import resolve_ngspice
    return resolve_ngspice(getattr(sl.ini, 'ngspice', ''))


_ngspice_exe = _resolve_ngspice_exe()
sl.ini.ngspice = _ngspice_exe or NGSPICE_COMMAND_DEFAULT
sl.ini.disp = 0  # Disable SLiCAP display messages


def _ensure_noise_dirs():
    ROOT_CIR_DIR.mkdir(parents=True, exist_ok=True)
    ROOT_LIB_DIR.mkdir(parents=True, exist_ok=True)
    BSIM_LIB_DIR.mkdir(parents=True, exist_ok=True)
    EKV_LIB_DIR.mkdir(parents=True, exist_ok=True)
    SPICE_LIB_DIR.mkdir(parents=True, exist_ok=True)
    WRAPPER_LIB_DIR.mkdir(parents=True, exist_ok=True)
    FITTING_WORK_DIR.mkdir(parents=True, exist_ok=True)
    FITTING_LOG_DIR.mkdir(parents=True, exist_ok=True)
    _migrate_legacy_nested_fitting_log_dirs()


def sanitize_library_package_name(name):
    """Return a filesystem-safe package name for a BSIM/EKV library stem."""
    text = str(name or "").strip()
    if not text:
        return "unnamed"
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    text = text.strip("._-")
    return text or "unnamed"


def bsim_library_stem(path_like):
    """Return the canonical source BSIM stem used for generated lib names."""
    path = user_path(path_like)
    stem = path.stem
    if stem.lower().endswith("_wrapper"):
        stem = stem[: -len("_wrapper")]
    return sanitize_library_package_name(stem)


def ekv_package_ini_path_for_bsim(bsim_path):
    return ROOT_LIB_DIR.joinpath(f"{bsim_library_stem(bsim_path)}.ini").resolve()


def ekv_lib_path_for_combo(bsim_path, device, corner):
    stem = bsim_library_stem(bsim_path)
    dev = sanitize_library_package_name(device)
    cor = sanitize_library_package_name(corner)
    return EKV_LIB_DIR.joinpath(f"EKV_{stem}_{dev}_{cor}.lib").resolve()


def spice_lib_path_for_combo(bsim_path, device, corner):
    stem = bsim_library_stem(bsim_path)
    dev = sanitize_library_package_name(device)
    cor = sanitize_library_package_name(corner)
    return SPICE_LIB_DIR.joinpath(f"SPICE_{stem}_{dev}_{cor}.lib").resolve()


def wrapper_lib_path_for_bsim(bsim_path):
    stem = bsim_library_stem(bsim_path)
    return WRAPPER_LIB_DIR.joinpath(f"{stem}_wrapper.l").resolve()


def _migrate_legacy_nested_fitting_log_dirs():
    """
    Keep a single canonical log directory (FITTING_LOG_DIR).

    If a legacy nested folder such as ``cir/Fitting/Fitting_log`` or
    ``cir/Fitting/Fitting_Log`` exists, move its files into FITTING_LOG_DIR
    and remove empty legacy directories.
    """
    try:
        work_root = FITTING_WORK_DIR.resolve()
        canonical = FITTING_LOG_DIR.resolve()
    except Exception:
        return

    if not FITTING_WORK_DIR.exists():
        return

    legacy_dirs = []
    try:
        for child in FITTING_WORK_DIR.iterdir():
            if not child.is_dir():
                continue
            if child.name.lower() != "fitting_log":
                continue
            try:
                resolved = child.resolve()
            except Exception:
                resolved = child
            if resolved == canonical:
                continue
            try:
                resolved.relative_to(work_root)
            except Exception:
                continue
            legacy_dirs.append(child)
    except Exception:
        return

    for legacy in legacy_dirs:
        try:
            for src in legacy.rglob("*"):
                if not src.is_file():
                    continue
                rel = src.relative_to(legacy)
                dst = FITTING_LOG_DIR.joinpath(rel)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    # Keep canonical file and drop duplicated legacy copy.
                    src.unlink()
                    continue
                shutil.move(str(src), str(dst))
            for path in sorted(legacy.rglob("*"), key=lambda p: len(p.parts), reverse=True):
                if path.is_dir():
                    try:
                        path.rmdir()
                    except OSError:
                        pass
            try:
                legacy.rmdir()
            except OSError:
                pass
        except Exception:
            # Best-effort migration only; never block normal fitting flow.
            continue


def _sanitize_log_token(value):
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value).strip())
    token = re.sub(r"_+", "_", token).strip("._-")
    return token or "unknown"


def _windows_long_path(path_like):
    if os.name != "nt":
        return ""
    try:
        buf = ctypes.create_unicode_buffer(4096)
        result = ctypes.windll.kernel32.GetLongPathNameW(str(Path(path_like)), buf, len(buf))
        if result:
            return buf.value
    except Exception:
        pass
    return ""


def _canonical_log_source_path(path_text):
    raw_text = normalize_user_path_text(path_text)
    if not raw_text:
        return None
    path = Path(raw_text)
    candidates = [path]
    if not path.is_absolute():
        candidates = [
            SCRIPT_DIR.joinpath(path),
            path,
        ]
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except Exception:
            resolved = candidate
        if resolved.exists():
            long_path = _windows_long_path(resolved)
            return Path(long_path).resolve() if long_path else resolved
    return None


def _lib_stem_from_source(source_lib):
    text = str(source_lib or "").strip().strip('"').strip("'")
    if not text:
        return ""
    match = re.search(r"(?i)\.lib\s+\"([^\"]+)\"", text)
    if match:
        text = match.group(1)
    else:
        parts = shlex.split(text, posix=False)
        if len(parts) >= 2 and parts[0].lower() == ".lib":
            text = parts[1].strip('"').strip("'")
    canonical_path = _canonical_log_source_path(text)
    stem = (canonical_path if canonical_path is not None else Path(text)).stem
    if stem.lower().endswith("_wrapper"):
        stem = stem[: -len("_wrapper")]
    return _sanitize_log_token(stem)


def _combo_log_dir(dev, source_lib=None):
    combo = _sanitize_log_token(dev)
    lib_stem = _lib_stem_from_source(source_lib)
    folder = f"{lib_stem}_{combo}" if lib_stem else combo
    return FITTING_LOG_DIR / folder


def _fit_param_file(dev, source_lib=None):
    return _combo_log_dir(dev, source_lib) / f"Fitted_parameters_{dev}.md"


def _ekv_param_file(dev, source_lib=None):
    # DC + noise now share one integrated parameter file.
    return _fit_param_file(dev, source_lib)


def _noise_param_file(dev, source_lib=None):
    # DC + noise now share one integrated parameter file.
    return _fit_param_file(dev, source_lib)


def _set_binkley_workdir():
    """Keep SLiCAP project outputs (csv\\html\\img\\sphinx\\tex\\txt\\...) under SLiCAP."""
    if Path.cwd() != SCRIPT_DIR:
        os.chdir(SCRIPT_DIR)
    # SLiCAP may run from FITTING_WORK_DIR during ngspice probes. Anchor csv/txt
    # outputs to the runtime folders to avoid relative-path drift.
    try:
        csv_dir = RUNTIME.joinpath("csv").resolve()
        txt_dir = RUNTIME.joinpath("txt").resolve()
        csv_dir.mkdir(parents=True, exist_ok=True)
        txt_dir.mkdir(parents=True, exist_ok=True)
        ini_obj = getattr(sl, "ini", None)
        if ini_obj is not None:
            setattr(ini_obj, "csv_path", str(csv_dir) + os.sep)
            setattr(ini_obj, "txt_path", str(txt_dir) + os.sep)
    except Exception:
        # Output-path anchoring is best effort and should never block flow.
        pass


def _prepare_mos_op_workspace():
    """Prepare workspace for SLiCAP MOS_OP.* files under <main folder>\\cir\\Fitting."""
    FITTING_WORK_DIR.mkdir(parents=True, exist_ok=True)

    if not FITTING_MOS_I_TEMPLATE_FILE.exists():
        raise FileNotFoundError(
            f"MOS_OP_I.cir template not found: {format_display_path(FITTING_MOS_I_TEMPLATE_FILE)}"
        )

    if not FITTING_MOS_V_TEMPLATE_FILE.exists():
        raise FileNotFoundError(f'Missing application resource: {FITTING_MOS_V_TEMPLATE_FILE}')

    if (
        not FITTING_WORK_MOS_I_FILE.exists()
        or FITTING_WORK_MOS_I_FILE.read_text() != FITTING_MOS_I_TEMPLATE_FILE.read_text()
    ):
        shutil.copy2(FITTING_MOS_I_TEMPLATE_FILE, FITTING_WORK_MOS_I_FILE)
    if (
        not FITTING_WORK_MOS_V_FILE.exists()
        or FITTING_WORK_MOS_V_FILE.read_text() != FITTING_MOS_V_TEMPLATE_FILE.read_text()
    ):
        shutil.copy2(FITTING_MOS_V_TEMPLATE_FILE, FITTING_WORK_MOS_V_FILE)


@contextmanager
def _slicap_mos_template_context():
    """
    SLiCAP MOS OP/noise routines read 'cir\\MOS_OP_I.cir' and 'cir\\MOS_OP_V.cir' from CWD.
    Keep source templates under FITTING_WORK_DIR\\Template\\MOS_OP_*.cir,
    sync working copies at FITTING_WORK_DIR\\MOS_OP_*.cir, and expose
    a temporary compatibility path only during the call.
    """
    cir_dir = Path("cir")
    created_cir_dir = not cir_dir.exists()
    cir_dir.mkdir(parents=True, exist_ok=True)

    src_i = Path("MOS_OP_I.cir")
    src_v = Path("MOS_OP_V.cir")
    dst_i = cir_dir.joinpath("MOS_OP_I.cir")
    dst_v = cir_dir.joinpath("MOS_OP_V.cir")
    shutil.copy2(src_i, dst_i)
    shutil.copy2(src_v, dst_v)
    try:
        yield
    finally:
        if dst_i.exists():
            dst_i.unlink()
        if dst_v.exists():
            dst_v.unlink()
        if created_cir_dir:
            try:
                cir_dir.rmdir()
            except OSError:
                pass


@contextmanager
def _pushd(path):
    old_cwd = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old_cwd)


def _resolve_noise_lib_path(lib_path):
    """Resolve library path for <main folder>\\lib and lib\\{BSIM,EKV}."""
    path = user_path(lib_path)
    if path.is_absolute():
        return path
    parts = path.parts
    if len(parts) >= 2 and parts[0].lower() == "lib" and parts[1].lower() == "bsim":
        return BSIM_LIB_DIR.joinpath(Path(*parts[2:])).resolve()
    if len(parts) >= 2 and parts[0].lower() == "lib" and parts[1].lower() == "ekv":
        return EKV_LIB_DIR.joinpath(Path(*parts[2:])).resolve()
    if parts and parts[0].lower() == "bsim":
        return BSIM_LIB_DIR.joinpath(Path(*parts[1:])).resolve()
    if parts and parts[0].lower() == "ekv":
        return EKV_LIB_DIR.joinpath(Path(*parts[1:])).resolve()
    if parts and parts[0].lower() == "lib":
        path = Path(*parts[1:])
    return ROOT_LIB_DIR.joinpath(path).resolve()


def _has_spice_unsafe_space(path_text):
    return any(ch.isspace() for ch in str(path_text))


def _windows_short_path(path_like):
    if os.name != "nt":
        return ""
    try:
        buf = ctypes.create_unicode_buffer(4096)
        result = ctypes.windll.kernel32.GetShortPathNameW(str(Path(path_like)), buf, len(buf))
        if result:
            return buf.value
    except Exception:
        pass
    return ""


def spice_path_reference(path_like, cwd=None, prefer_relative=True):
    """
    Return a SPICE-safe file reference.

    Python keeps absolute Path objects internally, while generated netlists prefer
    cwd-relative forward-slash references. If a relative reference would still
    contain spaces, Windows falls back to the 8.3 short absolute path when
    available because ngspice can split long quoted Windows paths at spaces.
    """
    raw_text = normalize_user_path_text(path_like)
    path = Path(raw_text)
    if not path.is_absolute():
        path = path.resolve()
    else:
        path = path.resolve()

    if prefer_relative and cwd is not None:
        try:
            rel_ref = os.path.relpath(path, Path(cwd).resolve()).replace("\\", "/")
            if rel_ref and not _has_spice_unsafe_space(rel_ref):
                return rel_ref
        except Exception:
            pass

    abs_ref = str(path).replace("\\", "/")
    if _has_spice_unsafe_space(abs_ref):
        short_ref = _windows_short_path(path)
        if short_ref:
            return short_ref.replace("\\", "/")
    return abs_ref


def spice_path_token(path_like, cwd=None, prefer_relative=True):
    ref = spice_path_reference(
        path_like,
        cwd=cwd,
        prefer_relative=prefer_relative,
    )
    if not ref or _has_spice_unsafe_space(ref):
        return f'"{ref}"'
    return ref


def _split_spice_lib_stmt(lib_stmt):
    """Split the file and tail without treating Windows backslashes as escapes."""
    match = re.fullmatch(
        r"""\.lib\s+("[^"]+"|'[^']+'|[^\s"']+)(?:\s+(.*))?""",
        str(lib_stmt).strip(),
        flags=re.IGNORECASE,
    )
    if match is not None:
        return match[1].strip("\"'"), match[2] or ""
    return None


def _as_spice_lib_stmt(lib_stmt, *, ngspice_cwd=None):
    """Keep the absolute host path unless rendering for an ngspice launch."""
    text = str(lib_stmt).strip()
    parsed = _split_spice_lib_stmt(text)
    if parsed is None:
        return text
    file_token, tail = parsed
    circuit_cwd = FITTING_WORK_DIR.joinpath("cir")
    token_path = user_path(file_token)
    if token_path.is_absolute():
        lib_file = token_path.resolve()
    else:
        candidate_paths = [
            circuit_cwd.joinpath(token_path).resolve(),
            FITTING_WORK_DIR.joinpath(token_path).resolve(),
        ]
        existing_candidate = next((candidate for candidate in candidate_paths if candidate.exists()), None)
        if existing_candidate is not None:
            lib_file = existing_candidate
        elif any(part in {".", ".."} for part in token_path.parts):
            lib_file = candidate_paths[0]
        else:
            lib_file = _resolve_noise_lib_path(file_token)

    reference = lib_file.as_posix()
    if ngspice_cwd is not None:
        reference = spice_path_reference(lib_file, cwd=ngspice_cwd)
    return f'.lib "{reference}" {tail}'.rstrip()


def resolve_bsim_input_path(lib_stmt):
    """Resolve BSIM '.lib ...' statement (or raw path) to an absolute BSIM file path."""

    def _resolve_token(token):
        path = user_path(token)
        if path.is_absolute():
            return path

        parts = path.parts
        lower = [p.lower() for p in parts]

        candidates = []
        if len(lower) >= 2 and lower[0] == "lib" and lower[1] == "bsim":
            candidates.append(BSIM_LIB_DIR.joinpath(Path(*parts[2:])).resolve())
        elif lower and lower[0] == "bsim":
            candidates.append(BSIM_LIB_DIR.joinpath(Path(*parts[1:])).resolve())
        elif lower and lower[0] == "lib":
            # "lib\\<file>" is often intended as BSIM input in this project.
            if len(parts) == 2:
                candidates.append(BSIM_LIB_DIR.joinpath(parts[1]).resolve())
                candidates.append(ROOT_LIB_DIR.joinpath(parts[1]).resolve())
            else:
                candidates.append(ROOT_LIB_DIR.joinpath(Path(*parts[1:])).resolve())
        else:
            candidates.append(BSIM_LIB_DIR.joinpath(path).resolve())
            candidates.append(PROJECT_ROOT.joinpath(path).resolve())
            candidates.append(ROOT_LIB_DIR.joinpath(path).resolve())

        for cand in candidates:
            if cand.exists():
                return cand
        return candidates[0]

    text = str(lib_stmt).strip()
    parsed = _split_spice_lib_stmt(text)
    if parsed is not None:
        return _resolve_token(parsed[0])
    return _resolve_token(text)


def load_cli_defaults():
    """Load defaults from EKV_BSIM.ini."""
    bsim_input = FALLBACK_BSIM_INPUT
    if _INI.has_option("paths", "fallback_bsim_input"):
        value = _INI.get("paths", "fallback_bsim_input").strip()
        if value:
            bsim_input = value
    return {
        "bsim_input": bsim_input,
    }


def build_runtime_baseline(bsim_input=None):
    """
    Build a read-only snapshot of the current converter runtime baseline.

    This helper only resolves paths and reports whether the current runtime
    assumptions appear to be satisfied. It must not trigger parser, fitting,
    cleanup, or any other side effects.
    """
    defaults = load_cli_defaults()
    bsim_spec = defaults["bsim_input"] if bsim_input is None else str(bsim_input).strip()

    bsim_path = resolve_bsim_input_path(bsim_spec)
    ngspice_path = str(_ngspice_exe).strip().strip('"').strip("'") if _ngspice_exe else ""

    return {
        "bsim_input_display": format_display_path(bsim_path),
        "bsim_input_exists": bsim_path.exists(),
        "ekv_bsim_ini_exists": EKV_BSIM_INI_FILE.exists(),
        "ngspice_resolved": ngspice_path or "NOT FOUND",
        "ngspice_found": bool(ngspice_path),
    }


def normalize_bsim_input_spec_for_persistence(input_spec):
    text = str(input_spec).strip()
    if not text:
        return text
    try:
        resolved = resolve_bsim_input_path(text)
    except Exception:
        return normalize_user_path_text(text)

    parsed = _split_spice_lib_stmt(text)
    if parsed is not None:
        _, tail = parsed
        token = format_persisted_path(resolved)
        if tail:
            return f'.lib "{token}" {tail}'
        return f'.lib "{token}"'
    return format_persisted_path(resolved)


def _update_ini_paths_section(updates):
    """
    Update keys in [paths] section while preserving other INI content/comments.
    """
    if not updates:
        return
    if not EKV_BSIM_INI_FILE.exists():
        raise FileNotFoundError(f"Missing project configuration file: {EKV_BSIM_INI_FILE}")

    lines = EKV_BSIM_INI_FILE.read_text(encoding="utf-8").splitlines(keepends=True)
    if not lines:
        raise ValueError(f"Empty configuration file: {EKV_BSIM_INI_FILE}")

    section_start = None
    section_end = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not (stripped.startswith("[") and stripped.endswith("]")):
            continue
        section_name = stripped[1:-1].strip().lower()
        if section_name == "paths":
            section_start = idx
            break

    if section_start is None:
        raise ValueError(f"[paths] section not found in {EKV_BSIM_INI_FILE}")

    for idx in range(section_start + 1, len(lines)):
        stripped = lines[idx].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            section_end = idx
            break

    newline = "\n"
    for line in lines:
        if line.endswith("\r\n"):
            newline = "\r\n"
            break
        if line.endswith("\n"):
            newline = "\n"
            break

    pending = {str(k).strip().lower(): str(v).strip() for k, v in updates.items()}
    for idx in range(section_start + 1, section_end):
        line = lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith(";") or stripped.startswith("#"):
            continue
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if not match:
            continue
        key = match.group(1).strip().lower()
        if key not in pending:
            continue
        lines[idx] = f"{match.group(1)} = {pending[key]}{newline}"
        del pending[key]
        if not pending:
            break

    if pending:
        insert_pos = section_end
        for key, value in pending.items():
            lines.insert(insert_pos, f"{key} = {value}{newline}")
            insert_pos += 1

    EKV_BSIM_INI_FILE.write_text("".join(lines), encoding="utf-8")

    if _INI.has_section("paths"):
        for key, value in updates.items():
            _INI.set("paths", str(key), str(value))


def save_cli_defaults(bsim_input=None):
    """
    Persist default library specs into EKV_BSIM.ini [paths] section.
    """
    defaults = load_cli_defaults()
    updates = {}
    if bsim_input is not None:
        value = normalize_bsim_input_spec_for_persistence(bsim_input)
        defaults["bsim_input"] = value
        updates["fallback_bsim_input"] = value
    _update_ini_paths_section(updates)
    return defaults


def _normalize_path_for_signature(path_like):
    text = str(path_like).strip()
    if text.startswith(EMBEDDED_TEMPLATE_EKV_LIB_SPEC):
        return text
    path = user_path(path_like)
    if not path.is_absolute():
        path = Path.cwd().joinpath(path)
    try:
        normalized = str(path.resolve())
    except Exception:
        normalized = str(path)
    normalized = normalized.replace("\\", "/")
    if os.name == "nt":
        normalized = normalized.lower()
    return normalized


def _canonical_signature_json(payload):
    return json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def signature_hash(payload):
    canonical_json = _canonical_signature_json(payload)
    return hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()


def build_stage_signature_payload(stage, model_name, corner, fitting_range, bsim_path, ekv_path):
    stage_name = str(stage).strip().lower()
    if stage_name not in ("gm", "noise"):
        raise ValueError(f"Unsupported signature stage: {stage}")

    return {
        "stage": stage_name,
        "model_name": str(model_name).strip(),
        "corner": str(corner).strip().upper(),
        "fitting_range": dict(fitting_range),
        "bsim_path": _normalize_path_for_signature(bsim_path),
        "ekv_path": _normalize_path_for_signature(ekv_path),
    }


def build_stage_signature(stage, model_name, corner, fitting_range, bsim_path, ekv_path):
    payload = build_stage_signature_payload(
        stage=stage,
        model_name=model_name,
        corner=corner,
        fitting_range=fitting_range,
        bsim_path=bsim_path,
        ekv_path=ekv_path,
    )
    return {
        "hash": signature_hash(payload),
        "payload": payload,
    }


def signature_header_lines(signature_meta):
    if not signature_meta:
        return []
    payload = signature_meta.get("payload")
    if not isinstance(payload, dict):
        return []
    sig_hash = str(signature_meta.get("hash", "")).strip() or signature_hash(payload)
    payload_json = _canonical_signature_json(payload)
    return [
        f"<!-- # SignatureHash = {sig_hash} -->",
        f"<!-- # SignaturePayload = {payload_json} -->",
    ]


def stage_signature_header_lines(stage, signature_meta):
    stage_name = str(stage).strip().lower()
    if stage_name not in ("gm", "noise"):
        raise ValueError(f"Unsupported stage signature label: {stage}")
    if not signature_meta:
        return []
    payload = signature_meta.get("payload")
    if not isinstance(payload, dict):
        return []
    sig_hash = str(signature_meta.get("hash", "")).strip() or signature_hash(payload)
    payload_json = _canonical_signature_json(payload)
    return [
        f"<!-- # SignatureHash[{stage_name}] = {sig_hash} -->",
        f"<!-- # SignaturePayload[{stage_name}] = {payload_json} -->",
    ]


def signature_comment_body(line):
    text = str(line).strip()
    if text.startswith("<!--") and text.endswith("-->"):
        text = text[4:-3].strip()
    if not text.startswith("#"):
        return None
    return text[1:].strip()


def read_signature_from_txt(file_path):
    path = Path(file_path)
    if not path.exists():
        return None

    signature_hash_value = None
    signature_payload = None
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for raw in f:
            if not raw.strip():
                continue
            body = signature_comment_body(raw)
            if body is None:
                break
            if body.startswith("SignatureHash") and "=" in body:
                signature_hash_value = body.split("=", 1)[1].strip()
            elif body.startswith("SignaturePayload") and "=" in body:
                payload_text = body.split("=", 1)[1].strip()
                try:
                    parsed = json.loads(payload_text)
                    if isinstance(parsed, dict):
                        signature_payload = parsed
                except Exception:
                    signature_payload = None

    if signature_payload is None and not signature_hash_value:
        return None
    if signature_payload is not None and not signature_hash_value:
        signature_hash_value = signature_hash(signature_payload)
    return {
        "hash": signature_hash_value,
        "payload": signature_payload,
    }


def read_stage_signatures_from_txt(file_path):
    path = Path(file_path)
    out = {"gm": None, "noise": None}
    if not path.exists():
        return out

    hash_map = {}
    payload_map = {}
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for raw in f:
            body = signature_comment_body(raw)
            if body is None:
                continue
            m_hash = re.match(r"^SignatureHash\[(gm|noise)\]\s*=\s*(.+)$", body, flags=re.IGNORECASE)
            if m_hash:
                stage = str(m_hash.group(1)).lower()
                hash_map[stage] = str(m_hash.group(2)).strip()
                continue
            m_payload = re.match(
                r"^SignaturePayload\[(gm|noise)\]\s*=\s*(.+)$",
                body,
                flags=re.IGNORECASE,
            )
            if m_payload:
                stage = str(m_payload.group(1)).lower()
                payload_text = str(m_payload.group(2)).strip()
                try:
                    parsed = json.loads(payload_text)
                    if isinstance(parsed, dict):
                        payload_map[stage] = parsed
                except Exception:
                    pass

    for stage in ("gm", "noise"):
        sig_hash = hash_map.get(stage)
        payload = payload_map.get(stage)
        if payload is None and not sig_hash:
            continue
        if payload is not None and not sig_hash:
            sig_hash = signature_hash(payload)
        out[stage] = {"hash": sig_hash, "payload": payload}
    return out


def _flatten_payload(payload, prefix=""):
    flat = {}
    if not isinstance(payload, dict):
        return flat
    for key in sorted(payload.keys()):
        field = f"{prefix}.{key}" if prefix else str(key)
        value = payload[key]
        if isinstance(value, dict):
            flat.update(_flatten_payload(value, field))
        else:
            flat[field] = value
    return flat


def diff_signature_payload(existing_payload, expected_payload):
    existing = _flatten_payload(existing_payload)
    expected = _flatten_payload(expected_payload)
    diffs = []
    for field in sorted(set(existing.keys()) | set(expected.keys())):
        old = existing.get(field)
        new = expected.get(field)
        if old != new:
            diffs.append({"field": field, "existing": old, "expected": new})
    return diffs


def compare_signature_meta(existing_signature, expected_signature):
    if not expected_signature:
        return True, []
    if not existing_signature:
        return False, [{"field": "signature", "existing": None, "expected": expected_signature.get("hash")}]

    expected_payload = expected_signature.get("payload")
    expected_hash = str(expected_signature.get("hash", "")).strip()
    if expected_payload and not expected_hash:
        expected_hash = signature_hash(expected_payload)

    existing_payload = existing_signature.get("payload")
    existing_hash = str(existing_signature.get("hash", "")).strip()
    if existing_payload and not existing_hash:
        existing_hash = signature_hash(existing_payload)

    if expected_hash and existing_hash and expected_hash == existing_hash:
        return True, []

    if isinstance(existing_payload, dict) and isinstance(expected_payload, dict):
        diffs = diff_signature_payload(existing_payload, expected_payload)
        if not diffs and expected_hash != existing_hash:
            diffs = [{"field": "signature_hash", "existing": existing_hash, "expected": expected_hash}]
        return False, diffs

    return False, [{"field": "signature_hash", "existing": existing_hash, "expected": expected_hash}]


@contextmanager
def suppress_output():
    """Suppress noisy Python/C-level output without mutating redirected stream FDs.

    Always mute OS file descriptors 1/2 (stdout/stderr), rather than
    `sys.stdout.fileno()` / `sys.stderr.fileno()`. This avoids corrupting or
    truncating caller-managed redirected files.
    """
    saved_stdout_fd = os.dup(1)
    saved_stderr_fd = os.dup(2)
    old_stdout = sys.stdout
    old_stderr = sys.stderr
    devnull_fd = os.open(os.devnull, os.O_WRONLY)
    devnull_stream = open(os.devnull, "w")

    try:
        try:
            old_stdout.flush()
        except Exception:
            pass
        try:
            old_stderr.flush()
        except Exception:
            pass

        os.dup2(devnull_fd, 1)
        os.dup2(devnull_fd, 2)
        sys.stdout = devnull_stream
        sys.stderr = devnull_stream
        yield
    finally:
        try:
            sys.stdout.flush()
        except Exception:
            pass
        try:
            sys.stderr.flush()
        except Exception:
            pass

        os.dup2(saved_stdout_fd, 1)
        os.dup2(saved_stderr_fd, 2)
        sys.stdout = old_stdout
        sys.stderr = old_stderr

        os.close(saved_stdout_fd)
        os.close(saved_stderr_fd)
        os.close(devnull_fd)
        devnull_stream.close()
