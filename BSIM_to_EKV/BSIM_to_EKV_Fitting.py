import SLiCAP as sl
import sympy as sp
import numpy as np
import os
import json
import re
import math
import io
import contextlib
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from pymoo.core.problem import Problem
from pymoo.algorithms.moo.nsga2 import NSGA2
from pymoo.algorithms.soo.nonconvex.ga import GA
from pymoo.optimize import minimize
from pymoo.operators.sampling.lhs import LHS
from pymoo.operators.crossover.sbx import SBX
from pymoo.operators.mutation.pm import PM
from scipy.optimize import differential_evolution

from BSIM_to_EKV.BSIM_to_EKV_Configuration import (
    FITTING_WORK_DIR,
    FITTING_LOG_DIR,
    DEFAULT_TEMPLATE_EKV_LIB,
    PHYSICAL_CONSTANTS,
    FITTING_CONTROLS,
    FITTING_CFG,
    NOISE_EXTRACTION_CFG,
    NGSPICE_OP_CFG,
    OPTIMIZER_CFG,
    POLARITY_DEFAULTS,
    _ngspice_exe,
    _ensure_noise_dirs,
    _combo_log_dir,
    _ekv_param_file,
    _noise_param_file,
    _set_binkley_workdir,
    _prepare_mos_op_workspace,
    _slicap_mos_template_context,
    _pushd,
    _resolve_noise_lib_path,
    _as_spice_lib_stmt,
    _is_embedded_template_spec,
    read_template_ekv_lib_text,
    stage_signature_header_lines,
    signature_comment_body,
    format_display_path,
    spice_path_token,
    suppress_output,
)


def _require_explicit_bsim_lib_stmt(lib_stmt, caller_name):
    text = str(lib_stmt).strip() if lib_stmt is not None else ""
    if text:
        return text
    raise ValueError(
        f"{caller_name}() now requires an explicit BSIM LIB statement. "
        "Pass LIB='.lib \"lib\\\\BSIM\\\\<file>.l\" <corner>'."
    )
from BSIM_to_EKV.BSIM_to_EKV_Plotting import (
    plot_performance_analysis,
    plot_noise_fitting,
    calculate_segmented_rms_errors,
)

Q_ELECTRON = PHYSICAL_CONSTANTS["q"]
LIGHT_SPEED = PHYSICAL_CONSTANTS["c"]
MU_0 = PHYSICAL_CONSTANTS["mu_0"]
EPSILON_SIO2 = PHYSICAL_CONSTANTS["epsilon_sio2"]
K_BOLTZMANN = PHYSICAL_CONSTANTS["k"]
ABS_TEMP = PHYSICAL_CONSTANTS["t"]
EPSILON_0 = PHYSICAL_CONSTANTS["epsilon_0"]
U_THERMAL = PHYSICAL_CONSTANTS["ut"]


def _tox_value_from_info(tox_info):
    if not isinstance(tox_info, dict) or not tox_info.get("ok"):
        reason = ""
        if isinstance(tox_info, dict):
            reason = str(tox_info.get("reason", "")).strip()
        raise ValueError(f"TOX extraction is required before fitting. {reason}".strip())
    value = float(tox_info.get("value"))
    if not np.isfinite(value) or value <= 0.0:
        raise ValueError(f"Invalid extracted TOX value: {value!r}")
    return value


def _cox_from_tox_value(tox_value):
    tox_value = float(tox_value)
    if not np.isfinite(tox_value) or tox_value <= 0.0:
        raise ValueError(f"Invalid TOX value: {tox_value!r}")
    return float(EPSILON_0 * EPSILON_SIO2 / tox_value)


def _i0_from_u0_ns_cox(u_0, n_s, c_ox):
    return float(2.0 * float(n_s) * float(u_0) * float(c_ox) * U_THERMAL**2)

def _normalize_polarity(dev):
    text = str(dev).strip().lower()
    if text in ("nch", "nmos"):
        return "nch"
    if text in ("pch", "pmos"):
        return "pch"
    raise ValueError(f"Unsupported device polarity: {dev}")


def _collect_symbol_names(*expressions):
    names = set()
    for expr in expressions:
        if expr is None:
            continue
        try:
            symbols = expr.free_symbols
        except Exception:
            continue
        for sym in symbols:
            names.add(str(sym))
    return names


def _dedup_list_keep_order(items):
    out = []
    seen = set()
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _print_terminal_section(title):
    print(f"\n=== {title} ===")


def _print_terminal_subsection(title):
    print(f"\n-- {title} --")


def _print_terminal_item(label, value):
    print(f"  - {label}: {value}")


def _print_indented_block(text, indent="  "):
    for raw_line in str(text).splitlines():
        if raw_line.strip():
            print(f"{indent}{raw_line}")
        else:
            print("")


def _run_minimize_with_indented_stdout(*args, indent="  ", **kwargs):
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        result = minimize(*args, **kwargs)
    captured = buffer.getvalue().strip("\n")
    if captured:
        _print_indented_block(captured, indent=indent)
    return result


def _print_optimizer_summary(stage_label, result, *, polish=True):
    iter_count = getattr(result, "nit", None)
    eval_count = getattr(result, "nfev", None)
    best_score = getattr(result, "fun", np.nan)
    _print_terminal_subsection(f"{stage_label} optimizer summary")
    if iter_count is not None:
        _print_terminal_item("DE iterations", iter_count)
    if eval_count is not None:
        _print_terminal_item("Function evaluations", eval_count)
    _print_terminal_item("Best score", f"{float(best_score):.6f}" if np.isfinite(best_score) else "nan")
    _print_terminal_item("Polish", "enabled" if polish else "disabled")


def _normalize_symbol_token(name):
    return "".join(ch for ch in str(name).upper() if ch.isalnum())


def _collect_circuit_name_pool(cir, *expressions):
    names = set(_collect_symbol_names(*expressions))
    try:
        for key in cir.parDefs.keys():
            names.add(str(key))
    except Exception:
        pass
    return names


def _build_keep_param_candidates(symbol_names, base_name, polarity=None):
    # Keep polarity arg for call-site compatibility; matching is suffix-agnostic.
    _ = polarity
    base = str(base_name)
    base_upper = base.upper()
    base_token = _normalize_symbol_token(base)
    candidates = [base]
    scored = []
    for name in [str(x) for x in (symbol_names or [])]:
        upper = name.upper()
        token = _normalize_symbol_token(name)
        match_rank = None
        if upper == base_upper:
            match_rank = 0
        elif token == base_token:
            match_rank = 1
        elif upper.startswith(base_upper + "_"):
            match_rank = 2
        elif token.startswith(base_token):
            match_rank = 3
        if match_rank is None:
            continue
        scored.append((match_rank, len(name), upper, name))

    scored.sort()
    for _, _, _, name in scored:
        candidates.append(name)
    return _dedup_list_keep_order(candidates)


def _resolve_symbol_name(symbol_names, base_name, polarity=None, required=True):
    """
    Resolve symbol name from expression symbols without constructing fixed suffix names.

    Priority:
    1) case-insensitive exact match of base name
    2) token-normalized match (remove non-alnum)
    3) prefixed/tagged symbol names (e.g., I_0_XXX)
    """
    _ = polarity
    names = [str(x) for x in (symbol_names or [])]
    if not names:
        if required:
            raise ValueError(f"Cannot resolve symbol '{base_name}': empty symbol set.")
        return None

    base_upper = str(base_name).upper()
    base_token = _normalize_symbol_token(base_name)

    scored = []
    for name in names:
        upper = name.upper()
        token = _normalize_symbol_token(name)

        match_rank = None
        if upper == base_upper:
            match_rank = 0
        elif token == base_token:
            match_rank = 1
        elif upper.startswith(base_upper + "_"):
            match_rank = 2
        elif upper.startswith(base_upper):
            match_rank = 3
        elif token.startswith(base_token):
            match_rank = 4

        if match_rank is None:
            continue
        scored.append((match_rank, len(name), upper, name))

    if scored:
        scored.sort()
        return scored[0][-1]

    if required:
        raise ValueError(f"Cannot resolve symbol '{base_name}' from current symbol set.")
    return None


def _resolve_symbol(sp_symbol_names, base_name, polarity=None, required=True):
    name = _resolve_symbol_name(
        symbol_names=sp_symbol_names,
        base_name=base_name,
        polarity=polarity,
        required=required,
    )
    if name is None:
        return None
    return sp.Symbol(name)


def _resolve_matching_symbols(sp_symbol_names, base_name, polarity=None):
    """Return every symbol matching a template parameter base name."""
    names = _build_keep_param_candidates(sp_symbol_names, base_name, polarity=polarity)
    return [sp.Symbol(name) for name in names if name in set(str(x) for x in (sp_symbol_names or []))]


def _assign_matching_symbol_values(param_values, symbol_names, base_name, value, polarity=None):
    for sym in _resolve_matching_symbols(symbol_names, base_name, polarity=polarity):
        param_values[str(sym)] = value


def _emit_progress(progress_cb, step_key, event, detail=None):
    if not callable(progress_cb):
        return
    try:
        progress_cb(step_key, event, detail)
    except Exception:
        # Progress reporting should never break fitting flow.
        pass


def _substitute_expression_params(expr, device_type, replacements):
    if expr is None:
        return None
    if not replacements:
        return expr
    expr_out = expr
    symbol_names = [str(sym) for sym in expr.free_symbols]
    for base_name, value in replacements.items():
        sym = _resolve_symbol(symbol_names, base_name, device_type, required=False)
        if sym is None:
            continue
        expr_out = sp.simplify(expr_out.subs(sym, float(value)))
    return expr_out


@contextmanager
def _slicap_noise_remove_compat(diag=None):
    """
    Compatibility guard for SLiCAP getSv_inoise() on versions that may raise
    FileNotFoundError when removing MOS_noise.csv twice.
    """
    try:
        import SLiCAP.SLiCAPngspice as slicap_ng
    except Exception:
        yield
        return

    remove_fn = getattr(slicap_ng, "remove", None)
    if not callable(remove_fn):
        yield
        return

    def _safe_remove(path):
        try:
            remove_fn(path)
        except FileNotFoundError:
            if str(path).strip().lower() == "mos_noise.csv":
                if isinstance(diag, dict):
                    diag["mos_noise_csv_missing"] = int(diag.get("mos_noise_csv_missing", 0)) + 1
                return
            raise

    slicap_ng.remove = _safe_remove
    try:
        yield
    finally:
        slicap_ng.remove = remove_fn


def _get_sv_inoise_with_compat(device, actual_id, vd, vs, vb, fmin, fmax, num_dec, compat_diag=None):
    with _slicap_noise_remove_compat(diag=compat_diag):
        return device.getSv_inoise(actual_id, vd, vs, vb, fmin, fmax, num_dec)


def _get_sv_inoise_from_vgs_with_compat(device, target_vgs, vd, vs, vb, fmin, fmax, num_dec, compat_diag=None):
    from SLiCAP.SLiCAPngspice import ngspice2traces

    vgs_signed = float(target_vgs)
    if device.dev[0].lower() == "p":
        vgs_signed = -abs(vgs_signed)

    with _slicap_noise_remove_compat(diag=compat_diag):
        old_cir_path = sl.ini.cir_path
        old_csv_path = sl.ini.csv_path
        old_txt_path = sl.ini.txt_path
        # ngspice2traces() writes unquoted output paths. Keep them relative
        # inside FITTING_WORK_DIR so Windows paths with spaces cannot break wrdata.
        sl.ini.cir_path = "cir/"
        sl.ini.csv_path = "csv/"
        sl.ini.txt_path = "txt/"

        cir_path = Path(sl.ini.cir_path)
        csv_path = Path(sl.ini.csv_path)
        txt_path = Path(sl.ini.txt_path)
        cir_path.mkdir(parents=True, exist_ok=True)
        csv_path.mkdir(parents=True, exist_ok=True)
        txt_path.mkdir(parents=True, exist_ok=True)

        txt = "MOS_noise\n"
        txt += f"{device.lib}\n\n"
        txt += f".param L      = {device.L}\n"
        txt += f".param W      = {device.W}\n"
        txt += f".param M      = {device.M}\n"
        txt += f".param VG     = {vgs_signed + vs}\n"
        txt += f".param VD     = {vd}\n"
        txt += f".param VS     = {vs}\n"
        txt += f".param VB     = {vb}\n"
        txt += f"{device.refDes} d g s b {device.dev} W={{W}} L={{L}} M={{M}}\n\n"
        txt += "V1 dd 0  dc {VD}\n"
        txt += "V2 g  0  dc {VG} ac 1\n"
        txt += "V3 s  0  dc {VS}\n"
        txt += "V4 b  0  dc {VB}\n"
        txt += "L1 d  dd 1G\n"
        txt += ".end"

        noise_cir = cir_path / "MOS_noise.cir"
        noise_csv = cir_path / "MOS_noise.csv"
        try:
            with noise_cir.open("w", encoding="utf-8") as handle:
                handle.write(txt)
            sim_cmd = f"noise V(d) V2 dec {num_dec} {fmin} {fmax}"
            names_dict = {"inoise": "inoise_spectrum"}
            output = ngspice2traces(
                "MOS_noise",
                sim_cmd,
                names_dict,
                stepCmd=None,
                traceType="onoise",
                squaredNoise=True,
                mode="hsa",
            )
        finally:
            sl.ini.cir_path = old_cir_path
            sl.ini.csv_path = old_csv_path
            sl.ini.txt_path = old_txt_path
            for path in (noise_cir, noise_csv):
                try:
                    path.unlink()
                except FileNotFoundError:
                    if path.name.lower() == "mos_noise.csv" and isinstance(compat_diag, dict):
                        compat_diag["mos_noise_csv_missing"] = int(compat_diag.get("mos_noise_csv_missing", 0)) + 1
        vgs_internal = abs(vgs_signed) if device.dev[0].lower() == "p" else vgs_signed
        if isinstance(output, tuple):
            if len(output) == 3:
                return output[0], output[1], output[2], vgs_internal
            if len(output) == 2:
                return output[0], output[1], None, vgs_internal
        return output, None, None, vgs_internal


def expand_expression(cir, expr_name, keep_params=None):
    """
    Expand expression while keeping certain parameters as symbols

    Parameters:
    cir - SLiCAP circuit object
    expr_name - name of the expression to expand
    keep_params - list of parameter names to keep as symbols (not expand)
    """
    constants = {
        'q': Q_ELECTRON,
        'c': LIGHT_SPEED,
        'mu_0': MU_0,
        'epsilon_SiO2': EPSILON_SIO2,
        'k': K_BOLTZMANN,
        'epsilon_0': EPSILON_0,
        'T': ABS_TEMP,
        'U_T': U_THERMAL,
        'Ut': U_THERMAL
    }

    if keep_params is None:
        keep_params = []
    structural_params = {
        "L",
        "W",
        "I_D",
    }

    if isinstance(expr_name, str):
        expr = cir.getParValue(expr_name, False)
    else:
        expr = expr_name

    if not hasattr(expr, 'free_symbols'):
        return expr

    par_defs = getattr(cir, "parDefs", {}) or {}
    par_def_names = {str(name) for name in par_defs}
    changed = True
    while changed:
        changed = False
        for sym in list(expr.free_symbols):
            sym_name = str(sym)

            # Skip parameters that should be kept as symbols
            if sym_name in keep_params:
                continue

            # L, W, and I_D are fitting/sampling axes. SLiCAP can expose local
            # defaults for L/W in parDefs, but substituting them here removes the
            # dimensions from the fitting expression.
            if sym_name in structural_params:
                continue

            if sym_name in constants:
                expr = expr.subs(sym, constants[sym_name])
                changed = True
                continue

            # Avoid noisy SLiCAP "parameter has not been defined" messages for
            # symbols that are deliberately left unresolved. Previously the
            # exception was swallowed, so the final fit was correct, but the
            # terminal looked like a hard failure.
            if sym_name not in par_def_names:
                local_base = None
                if sym_name.endswith("_X1"):
                    candidate = sym_name[:-3]
                    if candidate in par_def_names and candidate not in keep_params:
                        local_base = candidate
                if local_base is None:
                    continue
                lookup_name = local_base
            else:
                lookup_name = sym_name

            try:
                sym_value = cir.getParValue(lookup_name, False)
                if isinstance(sym_value, (int, float)) or sym_value.is_number:
                    continue
                if sym_value != sym:
                    expr = expr.subs(sym, sym_value)
                    changed = True
            except:
                pass

    return expr


def _resolve_noisynullor_subckt_name(device_type, ekv_lib_file):
    if _is_embedded_template_spec(ekv_lib_file):
        all_subckts = _extract_subckts_from_text(read_template_ekv_lib_text(ekv_lib_file))
        source_label = "embedded EKV template"
    else:
        all_subckts = _extract_subckts(ekv_lib_file)
        source_label = format_display_path(ekv_lib_file)
    noisy_subckts = [
        item for item in all_subckts
        if (
            "noisynullor" in str(item["name"]).lower()
            or "noisy_nullor" in str(item["name"]).lower()
        )
    ]
    if not noisy_subckts:
        raise ValueError(f"No noisyNullor subckt found in EKV lib: {source_label}")
    if len(noisy_subckts) == 1:
        return noisy_subckts[0]["name"]

    scored = []
    for item in noisy_subckts:
        name = str(item["name"])
        lower = name.lower()
        params = set(item.get("params", []))
        node_count = len(item.get("nodes", []))
        score = 0
        score += 10 * _polarity_name_score(device_type, name)
        if node_count == 4:
            score += 3
        if {"ID", "IG", "W", "L"}.issubset(params):
            score += 2
        if "simple" in lower:
            score -= 4
        scored.append((score, len(name), lower, name))
    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    return scored[0][-1]

class MultiDimensionEKVFittingProblem(Problem):
    def __init__(
        self,
        w_values,
        l_values,
        traces_dict,
        g_m_expr,
        V_GS_expr,
        device_type='nch',
        valid_wl=None,
        tox_info=None,
    ):
        """
        Initialize multi-dimensional EKV fitting problem

        Parameters:
        w_values - List of W values to optimize for
        l_values - List of L values to optimize for
        traces_dict - Nested dictionary with format {W: {L: {parameter_data}}}
        g_m_expr, V_GS_expr - SymPy expressions
        device_type - 'nch' or 'pch'
        """
        self.device_type = device_type
        self.tox_info = dict(tox_info or {})
        self.tox_value = _tox_value_from_info(self.tox_info)
        self.c_ox_value = _cox_from_tox_value(self.tox_value)

        # Collect all symbols from the expressions
        all_symbols = g_m_expr.free_symbols | V_GS_expr.free_symbols
        self.all_symbols = sorted(all_symbols, key=lambda x: str(x))

        symbol_names = [str(sym) for sym in self.all_symbols]
        self._sym_name_l = _resolve_symbol_name(symbol_names, "L", device_type)
        self._sym_name_w = _resolve_symbol_name(symbol_names, "W", device_type)
        self._sym_name_id = _resolve_symbol_name(symbol_names, "I_D", device_type)
        self._sym_name_theta = _resolve_symbol_name(symbol_names, "Theta", device_type)
        self._sym_name_i0 = _resolve_symbol_name(symbol_names, "I_0", device_type, required=False)
        self._sym_name_u0 = _resolve_symbol_name(symbol_names, "u_0", device_type)
        self._sym_name_cox = _resolve_symbol_name(symbol_names, "C_OX", device_type, required=False)
        self._sym_name_tox = _resolve_symbol_name(symbol_names, "TOX", device_type, required=False)
        self._sym_name_e_crit = _resolve_symbol_name(symbol_names, "E_CRIT", device_type)
        self._sym_name_ns = _resolve_symbol_name(symbol_names, "N_s", device_type)
        self._sym_name_vth = _resolve_symbol_name(symbol_names, "Vth", device_type, required=False)
        self._sym_name_beta = _resolve_symbol_name(symbol_names, "beta", device_type, required=False)

        # Classify symbols: fixed vs fitting
        self.fixed_params = [self._sym_name_l, self._sym_name_w, self._sym_name_id]
        self.has_beta = self._sym_name_beta is not None

        # Dynamic fitting parameters. Stage 1a may substitute Vth/beta defaults out
        # of the expressions so only the gm-driving parameters remain active.
        self.fitting_params = ["Theta", "u_0", "E_CRIT", "N_s"]
        if self._sym_name_vth is not None:
            self.fitting_params.append("Vth")
        if self.has_beta:
            self.fitting_params.append("beta")

        # Boundaries are configured in EKV_BSIM.ini [Fitting_cfg_gm_noise].
        # Canonical order: [Theta, u_0, E_CRIT, N_s, Vth] (+ beta_1 when present)
        polarity_key = _normalize_polarity(device_type)
        bounds_mode = "with_beta" if self.has_beta else "no_beta"
        stage1_bounds = FITTING_CFG["bounds"]["stage1"][polarity_key][bounds_mode]
        full_xl = np.array(stage1_bounds["xl"], dtype=float)
        full_xu = np.array(stage1_bounds["xu"], dtype=float)
        canonical_order = ["Theta", "u_0", "E_CRIT", "N_s", "Vth"] + (["beta"] if self.has_beta else [])
        selected_indices = [canonical_order.index(name) for name in self.fitting_params]
        xl = full_xl[selected_indices]
        xu = full_xu[selected_indices]
        n_var = len(xl)
        
        # Stage1 primary objective is gm. V_GS remains a tie-break/diagnostic quantity.
        super().__init__(n_var=n_var, n_obj=1, n_constr=0, elementwise_evaluation=False)
        
        self.xl = xl
        self.xu = xu

        self.symbol_name_map = {str(sym): sym for sym in self.all_symbols}
        
        # Create lambdify functions using the fixed symbol order
        self.g_m_func = sp.lambdify(self.all_symbols, g_m_expr, modules=['numpy', {'sqrt': np.sqrt}])
        self.vgs_func = sp.lambdify(self.all_symbols, V_GS_expr, modules=['numpy', {'sqrt': np.sqrt}])
        
        self._fitting_symbol_names = {
            "Theta": self._sym_name_theta,
            "u_0": self._sym_name_u0,
            "E_CRIT": self._sym_name_e_crit,
            "N_s": self._sym_name_ns,
            "Vth": self._sym_name_vth,
            "beta": self._sym_name_beta,
        }

        # Print compact fitting summary
        print(f"Fitting params: {self.fitting_params}")
        print(f"Beta parameter detected: {self.has_beta}")

        # Define fixed parameters and effective geometry pairs.
        self.w_values = [float(v) for v in np.array(w_values, dtype=float).reshape(-1)]
        self.l_values = [float(v) for v in np.array(l_values, dtype=float).reshape(-1)]
        if valid_wl is None:
            pairs = [(float(W), float(L)) for W in self.w_values for L in self.l_values]
        else:
            pairs = [(float(W), float(L)) for W, L in valid_wl]
        seen = set()
        self.valid_wl = []
        for W, L in pairs:
            key = (float(W), float(L))
            if key in seen:
                continue
            seen.add(key)
            self.valid_wl.append(key)
        if not self.valid_wl:
            raise ValueError("MultiDimensionEKVFittingProblem requires at least one valid (W,L) pair.")
        self.traces_dict = traces_dict

    def _build_args(self, fitting_vals, W, L, I_D):
        """
        Build argument list for the lambdified functions based on symbol order
        fitting_vals follow self.fitting_params ordering.
        """
        fitting_map = {
            name: fitting_vals[idx]
            for idx, name in enumerate(self.fitting_params)
        }

        param_values = {
            self._sym_name_l: L,
            self._sym_name_w: W,
            self._sym_name_id: I_D,
        }
        for name, sym_name in self._fitting_symbol_names.items():
            if sym_name is None or name not in fitting_map:
                continue
            param_values[sym_name] = fitting_map[name]
            _assign_matching_symbol_values(
                param_values,
                self.symbol_name_map.keys(),
                name,
                fitting_map[name],
                polarity=self.device_type,
            )

        if self._sym_name_tox is not None:
            param_values[self._sym_name_tox] = self.tox_value
            _assign_matching_symbol_values(
                param_values,
                self.symbol_name_map.keys(),
                "TOX",
                self.tox_value,
                polarity=self.device_type,
            )
        if self._sym_name_cox is not None:
            param_values[self._sym_name_cox] = self.c_ox_value
            _assign_matching_symbol_values(
                param_values,
                self.symbol_name_map.keys(),
                "C_OX",
                self.c_ox_value,
                polarity=self.device_type,
            )
        if self._sym_name_i0 is not None:
            u0_val = fitting_map.get("u_0")
            ns_val = fitting_map.get("N_s")
            if u0_val is None or ns_val is None:
                raise ValueError("Cannot derive I_0 without u_0 and N_s.")
            i0_val = _i0_from_u0_ns_cox(u0_val, ns_val, self.c_ox_value)
            param_values[self._sym_name_i0] = i0_val
            _assign_matching_symbol_values(
                param_values,
                self.symbol_name_map.keys(),
                "I_0",
                i0_val,
                polarity=self.device_type,
            )

        args = []
        for sym in self.all_symbols:
            sym_name = str(sym)
            if sym_name in param_values:
                args.append(param_values[sym_name])
            else:
                raise ValueError(f"Unknown symbol: {sym_name}")

        return args

    def _evaluate(self, X, out, *args, **kwargs):
        """Evaluate stage1 primary objective error (gm only)."""
        n_points = X.shape[0]
        F = np.zeros((n_points, 1))
        
        for i in range(n_points):
            try:
                fitting_vals = X[i]  # [Theta, u_0, E_CRIT, N_s, Vth] or with beta
                
                # Initialize primary objective accumulators
                all_errors = {'gm': []}
                
                # Iterate through all W,L combinations
                for W, L in self.valid_wl:
                    traces = _lookup_trace_bucket(self.traces_dict, W, L)
                    if not traces:
                        continue

                    id_data = traces['id']
                    gm_data = traces['gm']
                    # Process each ID point
                    for j, id_val in enumerate(id_data):
                        try:
                            # Build exact parameter list
                            func_args = self._build_args(fitting_vals, W, L, id_val)

                            gm_pred = self.g_m_func(*func_args)

                            # Calculate relative errors
                            if np.isfinite(gm_pred) and gm_data[j] != 0:
                                all_errors['gm'].append(((gm_pred - gm_data[j]) / gm_data[j])**2)
                        except Exception as e:
                            continue

                # Calculate RMSE
                f1 = np.sqrt(np.mean(all_errors['gm'])) if all_errors['gm'] else 1e10
                F[i] = [f1]

            except Exception as e:
                print(f"Parameter {i} error: {e}")
                F[i] = [1e10]

        out["F"] = F

    def compute_vgs_rmse(self, fitting_vals, error_mode="abs", rel_eps=1e-3):
        """
        Compute vgs diagnostic error for one candidate solution.
        Used only for tie-break/diagnostics (not NSGA2 objective).
        """
        mode = str(error_mode).strip().lower()
        if mode not in ("abs", "relative"):
            mode = "abs"

        rel_eps = max(float(rel_eps), 1e-12)
        err_sq = []
        for W, L in self.valid_wl:
            traces = _lookup_trace_bucket(self.traces_dict, W, L)
            if not traces:
                continue
            id_data = traces['id']
            vgs_data = traces['vgs']
            for j, id_val in enumerate(id_data):
                try:
                    func_args = self._build_args(fitting_vals, W, L, id_val)
                    vgs_pred = self.vgs_func(*func_args)
                    vgs_ref = vgs_data[j]
                    if not (np.isfinite(vgs_pred) and np.isfinite(vgs_ref)):
                        continue
                    delta = float(vgs_pred) - float(vgs_ref)
                    if mode == "relative":
                        denom = max(abs(float(vgs_ref)), rel_eps)
                        delta = delta / denom
                    err_sq.append(delta * delta)
                except Exception:
                    continue
        if not err_sq:
            return 1e10
        return float(np.sqrt(np.mean(err_sq)))

class CissFittingProblem(Problem):
    def __init__(
        self,
        w_values,
        l_values,
        traces_dict,
        c_iss_expr,
        best_solution_stage1,
        device_type='nch',
        valid_wl=None,
        tox_info=None,
    ):
        """
        Initialize Ciss fitting problem (Stage 2)

        Parameters:
        w_values - List of W values to optimize for
        l_values - List of L values to optimize for
        traces_dict - Nested dictionary with format {W: {L: {parameter_data}}}
        c_iss_expr - SymPy expression for c_iss
        best_solution_stage1 - Best solution from stage 1 [Theta, u_0, E_CRIT, N_s, Vth, (beta)]
        device_type - 'nch' or 'pch'
        """
        self.device_type = device_type
        self.best_solution_stage1 = best_solution_stage1
        self.tox_info = dict(tox_info or {})
        self.tox_value = _tox_value_from_info(self.tox_info)
        self.c_ox_value = _cox_from_tox_value(self.tox_value)

        # Collect all symbols from the expression
        self.all_symbols = sorted(c_iss_expr.free_symbols, key=lambda x: str(x))

        symbol_names = [str(sym) for sym in self.all_symbols]
        self._sym_name_l = _resolve_symbol_name(symbol_names, "L", device_type)
        self._sym_name_w = _resolve_symbol_name(symbol_names, "W", device_type)
        self._sym_name_id = _resolve_symbol_name(symbol_names, "I_D", device_type)
        self._sym_name_theta = _resolve_symbol_name(symbol_names, "Theta", device_type, required=False)
        self._sym_name_i0 = _resolve_symbol_name(symbol_names, "I_0", device_type, required=False)
        self._sym_name_e_crit = _resolve_symbol_name(symbol_names, "E_CRIT", device_type, required=False)
        self._sym_name_ns = _resolve_symbol_name(symbol_names, "N_s", device_type, required=False)
        self._sym_name_vth = _resolve_symbol_name(symbol_names, "Vth", device_type, required=False)
        self._sym_name_cox = _resolve_symbol_name(symbol_names, "C_OX", device_type, required=False)
        self._sym_name_tox = _resolve_symbol_name(symbol_names, "TOX", device_type, required=False)
        self._sym_name_u0 = _resolve_symbol_name(symbol_names, "u_0", device_type, required=False)
        self._sym_name_cgso = _resolve_symbol_name(symbol_names, "CGSO", device_type)
        self._sym_name_beta = _resolve_symbol_name(symbol_names, "beta", device_type, required=False)

        # Check if beta is present in stage 1 solution and expression symbols
        self.has_beta = (len(best_solution_stage1) == 6) and (self._sym_name_beta is not None)

        # Capacitance fitting parameters - unsuffixed user-facing names.
        # C_OX is fixed by extracted TOX.
        self.fitting_params = ["CGSO"]

        # Boundaries are configured in EKV_BSIM.ini [Fitting_cfg_gm_noise].
        # Parameter order: [CGSO]
        ciss_bounds = FITTING_CFG["bounds"]["stage2_ciss"]
        xl = np.array(ciss_bounds["xl"], dtype=float)
        xu = np.array(ciss_bounds["xu"], dtype=float)
        n_var = len(self.fitting_params)
        if xl.shape != (n_var,) or xu.shape != (n_var,):
            raise ValueError("Stage 2 ciss bounds must contain one value for CGSO only.")

        super().__init__(n_var=n_var, n_obj=1, n_constr=0, elementwise_evaluation=False)

        self.xl = xl
        self.xu = xu

        # Create lambdify function for c_iss
        self.c_iss_func = sp.lambdify(self.all_symbols, c_iss_expr, modules=['numpy', {'sqrt': np.sqrt}])
        self.symbol_name_map = {str(sym): sym for sym in self.all_symbols}

        # Print compact fitting summary
        _print_terminal_subsection("Stage 2 ciss fitting setup")
        _print_terminal_item("Fitting params", self.fitting_params)

        # Define fixed parameters and effective geometry pairs.
        self.w_values = [float(v) for v in np.array(w_values, dtype=float).reshape(-1)]
        self.l_values = [float(v) for v in np.array(l_values, dtype=float).reshape(-1)]
        if valid_wl is None:
            pairs = [(float(W), float(L)) for W in self.w_values for L in self.l_values]
        else:
            pairs = [(float(W), float(L)) for W, L in valid_wl]
        seen = set()
        self.valid_wl = []
        for W, L in pairs:
            key = (float(W), float(L))
            if key in seen:
                continue
            seen.add(key)
            self.valid_wl.append(key)
        if not self.valid_wl:
            raise ValueError("CissFittingProblem requires at least one valid (W,L) pair.")
        self.traces_dict = traces_dict

    def _build_args(self, fitting_vals, W, L, I_D):
        """
        Build argument list for the lambdified function based on symbol order
        fitting_vals: [CGSO]
        """
        # Extract stage 1 parameters
        Theta_best = self.best_solution_stage1[0]
        u_0_best = self.best_solution_stage1[1]
        E_CRIT_best = self.best_solution_stage1[2]
        N_s_best = self.best_solution_stage1[3]
        Vth_best = self.best_solution_stage1[4]
        I_0_best = _i0_from_u0_ns_cox(u_0_best, N_s_best, self.c_ox_value)

        CGSO_fit, = fitting_vals

        # Create parameter values dictionary (support both C_OX-based and TOX/u_0-based c_iss forms)
        param_values = {
            self._sym_name_l: L,
            self._sym_name_w: W,
            self._sym_name_id: I_D,
        }

        if self._sym_name_theta is not None:
            param_values[self._sym_name_theta] = Theta_best
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "Theta", Theta_best, polarity=self.device_type)
        if self._sym_name_i0 is not None:
            param_values[self._sym_name_i0] = I_0_best
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "I_0", I_0_best, polarity=self.device_type)
        if self._sym_name_e_crit is not None:
            param_values[self._sym_name_e_crit] = E_CRIT_best
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "E_CRIT", E_CRIT_best, polarity=self.device_type)
        if self._sym_name_ns is not None:
            param_values[self._sym_name_ns] = N_s_best
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "N_s", N_s_best, polarity=self.device_type)
        if self._sym_name_vth is not None:
            param_values[self._sym_name_vth] = Vth_best
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "Vth", Vth_best, polarity=self.device_type)

        if self._sym_name_cox is not None:
            param_values[self._sym_name_cox] = self.c_ox_value
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "C_OX", self.c_ox_value, polarity=self.device_type)
        if self._sym_name_tox is not None:
            param_values[self._sym_name_tox] = self.tox_value
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "TOX", self.tox_value, polarity=self.device_type)
        if self._sym_name_u0 is not None:
            param_values[self._sym_name_u0] = u_0_best
            _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "u_0", u_0_best, polarity=self.device_type)

        param_values[self._sym_name_cgso] = CGSO_fit
        _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "CGSO", CGSO_fit, polarity=self.device_type)

        # Add beta if present
        if self.has_beta:
            beta_best = self.best_solution_stage1[5]
            if self._sym_name_beta is not None:
                param_values[self._sym_name_beta] = beta_best
                _assign_matching_symbol_values(param_values, self.symbol_name_map.keys(), "beta", beta_best, polarity=self.device_type)

        args = []
        for sym in self.all_symbols:
            sym_name = str(sym)
            if sym_name in param_values:
                args.append(param_values[sym_name])
            else:
                raise ValueError(f"Unknown symbol: {sym_name}")

        return args

    def _evaluate(self, X, out, *args, **kwargs):
        """
        Evaluate Ciss fitting errors across multiple W and L values
        """
        n_points = X.shape[0]
        F = np.zeros((n_points, 1))  # n_obj = 1 (ciss only)

        for i in range(n_points):
            try:
                fitting_vals = X[i]  # [CGSO]

                # Initialize error accumulator
                all_errors = []

                # Iterate through all W,L combinations
                for W, L in self.valid_wl:
                    traces = _lookup_trace_bucket(self.traces_dict, W, L)
                    if not traces:
                        continue

                    id_data = traces['id']
                    ciss_data = traces['ciss']

                    # Process each ID point
                    for j, id_val in enumerate(id_data):
                        try:
                            # Build exact parameter list
                            func_args = self._build_args(fitting_vals, W, L, id_val)

                            ciss_pred = self.c_iss_func(*func_args)

                            # Calculate relative errors
                            if np.isfinite(ciss_pred) and ciss_data[j] != 0:
                                all_errors.append(((ciss_pred - ciss_data[j]) / ciss_data[j])**2)
                        except Exception as e:
                            continue

                # Calculate RMSE
                f1 = np.sqrt(np.mean(all_errors)) if all_errors else 1e10
                F[i] = [f1]

            except Exception as e:
                print(f"Parameter {i} error: {e}")
                F[i] = [1e10]

        out["F"] = F

def build_valid_wl_pairs(W_values, L_values, strict_gt=True, wl_ratio_min=1.0):
    """
    Build geometry pairs for sampling/fitting.
    When strict_gt=True, only keep pairs with W > k*L.
    """
    w_arr = [float(v) for v in np.array(W_values, dtype=float).reshape(-1)]
    l_arr = [float(v) for v in np.array(L_values, dtype=float).reshape(-1)]
    ratio = float(wl_ratio_min)
    if not np.isfinite(ratio) or ratio <= 0.0:
        raise ValueError(f"Invalid wl_ratio_min={wl_ratio_min!r}; expected finite value > 0.")
    out = []
    for W in w_arr:
        for L in l_arr:
            threshold = ratio * L
            if strict_gt:
                if not (W > threshold):
                    continue
            else:
                if not (W >= threshold):
                    continue
            out.append((float(W), float(L)))
    return out


def _trace_wl_pairs(traces_dict):
    """Return exact geometry pairs available in the gmfitting trace cache."""
    if not isinstance(traces_dict, dict):
        return []

    out = []
    seen = set()
    for w_key, l_dict in traces_dict.items():
        if not isinstance(l_dict, dict):
            continue
        try:
            W = float(w_key)
        except Exception:
            continue
        if not np.isfinite(W) or W <= 0.0:
            continue
        for l_key, trace in l_dict.items():
            if not isinstance(trace, dict):
                continue
            try:
                L = float(l_key)
            except Exception:
                continue
            if not np.isfinite(L) or L <= 0.0:
                continue
            key = (W, L)
            if key in seen:
                continue
            seen.add(key)
            out.append(key)
    return out


def _filter_valid_wl_by_ratio(valid_wl, strict_gt=True, wl_ratio_min=1.0):
    ratio = float(wl_ratio_min)
    if not np.isfinite(ratio) or ratio <= 0.0:
        raise ValueError(f"Invalid wl_ratio_min={wl_ratio_min!r}; expected finite value > 0.")
    out = []
    for W, L in valid_wl or []:
        W_f = float(W)
        L_f = float(L)
        threshold = ratio * L_f
        if strict_gt:
            if not (W_f > threshold):
                continue
        else:
            if not (W_f >= threshold):
                continue
        out.append((W_f, L_f))
    return out


def _format_wl_range(lmin, lmax, wmin, wmax):
    return f"L=[{float(lmin):.3e},{float(lmax):.3e}], W=[{float(wmin):.3e},{float(wmax):.3e}]"


def _effective_range_from_pairs(valid_wl):
    pairs = [(float(W), float(L)) for W, L in (valid_wl or [])]
    if not pairs:
        return None
    w_vals = [W for W, _ in pairs]
    l_vals = [L for _, L in pairs]
    return {
        "Lmin": min(l_vals),
        "Lmax": max(l_vals),
        "Wmin": min(w_vals),
        "Wmax": max(w_vals),
    }


def _resolve_fitting_geometry_range(auto_lmin, auto_lmax, auto_wmin, auto_wmax):
    auto_range = {
        "Lmin": float(auto_lmin),
        "Lmax": float(auto_lmax),
        "Wmin": float(auto_wmin),
        "Wmax": float(auto_wmax),
    }
    for key, value in auto_range.items():
        if not np.isfinite(value) or value <= 0.0:
            raise ValueError(f"Invalid fitting range value {key}={value!r}; expected finite value > 0.")
    if auto_range["Lmin"] >= auto_range["Lmax"]:
        raise ValueError("Invalid fitting range: fitting_lmax must be greater than fitting_lmin.")
    if auto_range["Wmin"] >= auto_range["Wmax"]:
        raise ValueError("Invalid fitting range: fitting_wmax must be greater than fitting_wmin.")
    return {
        "auto": auto_range,
        "effective": auto_range,
    }


def _filter_valid_wl_by_fitting_range(valid_wl, range_info):
    if not range_info:
        return [(float(W), float(L)) for W, L in (valid_wl or [])]
    effective = dict(range_info.get("effective") or {})
    if not effective:
        return [(float(W), float(L)) for W, L in (valid_wl or [])]
    out = []
    for W, L in valid_wl:
        W_f = float(W)
        L_f = float(L)
        if effective["Wmin"] <= W_f <= effective["Wmax"] and effective["Lmin"] <= L_f <= effective["Lmax"]:
            out.append((W_f, L_f))
    return out


def _geometry_grid_from_fitting_range(auto_lmin, auto_lmax, auto_wmin, auto_wmax, gridnumL, gridnumW):
    range_info = _resolve_fitting_geometry_range(auto_lmin, auto_lmax, auto_wmin, auto_wmax)
    effective = dict(range_info.get("effective") or {})
    if not effective:
        effective = {
            "Lmin": float(auto_lmin),
            "Lmax": float(auto_lmax),
            "Wmin": float(auto_wmin),
            "Wmax": float(auto_wmax),
        }
    return (
        np.geomspace(effective["Lmin"], effective["Lmax"], gridnumL),
        np.geomspace(effective["Wmin"], effective["Wmax"], gridnumW),
        range_info,
    )


def getNgspiceResult(W_values, L_values, LIB, DEV, Npts, model_name=None, valid_wl=None):
    refDes = NGSPICE_OP_CFG["refdes"]
    M = NGSPICE_OP_CFG["m"]  # Number of devices in parallel
    # SLiCAP writes and runs MOS_OP.cir in FITTING_WORK_DIR, not cir/.
    spice_lib = _as_spice_lib_stmt(LIB, ngspice_cwd=FITTING_WORK_DIR)

    DEV = _normalize_polarity(DEV)
    model_name = model_name or DEV

    # OP sampling defaults are centralized in EKV_BSIM.ini.
    # vgs_start/vgs_stop define the external V(g)-V(s) magnitude range.
    VDD = NGSPICE_OP_CFG["vdd"]
    VGS_START_MAG = abs(float(NGSPICE_OP_CFG["vgs_start"]))
    VGS_STOP_MAG = abs(float(NGSPICE_OP_CFG["vgs_stop"]))
    VS_CFG = float(NGSPICE_OP_CFG["vs"])
    VDS_CFG = float(NGSPICE_OP_CFG["vds"])
    VBS_CFG = float(NGSPICE_OP_CFG["vbs"])
    if DEV == "pch":
        VS = VDD
        VD = VDD - VDS_CFG
        VB = VDD - VBS_CFG
    else:
        VS = VS_CFG
        VD = VS + VDS_CFG
        VB = VS + VBS_CFG

    freq = NGSPICE_OP_CFG["freq_in"]
    # External VGS magnitude range: NMOS start->stop, PMOS -start->-stop.
    vgs_ext_start = VGS_START_MAG if DEV == "nch" else -VGS_START_MAG
    vgs_ext_stop = VGS_STOP_MAG if DEV == "nch" else -VGS_STOP_MAG
    npts_eff = max(int(Npts), 1)
    traces_dict = {}
    if valid_wl is None:
        wl_pairs = [(float(W), float(L)) for W in W_values for L in L_values]
    else:
        wl_pairs = [(float(W), float(L)) for W, L in valid_wl]

    for W_v, L_v in wl_pairs:
        traces_dict.setdefault(W_v, {})
        # Create the device and VGS sweep.
        device = sl.MOS(refDes, spice_lib, model_name, W_v, L_v, M)
        # SLiCAP getOPvg(step=[start, num, delta]) uses the 3rd entry as delta (not stop).
        vg_start = VS + vgs_ext_start
        vgs_span = vgs_ext_stop - vgs_ext_start
        vg_step = vgs_span / max(npts_eff - 1, 1)
        step = [vg_start, npts_eff, vg_step] if (npts_eff > 1 and abs(vgs_span) > 0.0) else False

        # use NGspice to get BSIM data
        _prepare_mos_op_workspace()
        with _pushd(FITTING_WORK_DIR):
            with _slicap_mos_template_context():
                with suppress_output():
                    device.getOPvg(vg_start, VD, VS, VB, freq, step)
        if step:
            # Fail fast if template/backend does not actually apply VG stepping.
            vgs_raw = np.array(device.params.get('v(vgs)', []), dtype=float)
            vgs_finite = vgs_raw[np.isfinite(vgs_raw)]
            vgs_span_measured = float(np.ptp(vgs_finite)) if vgs_finite.size else 0.0
            min_expected_span = max(abs(vg_step) * 0.5, 1e-12)
            if vgs_span_measured < min_expected_span:
                raise RuntimeError(
                    "Ineffective VGS sweep detected in getOPvg(): "
                    f"requested_step={vg_step:.6e}, measured_vgs_span={vgs_span_measured:.6e}. "
                    "Check MOS_OP_V.cir sweep loop and source node mapping."
                )

        id_trace = _internal_signed_quantity(device.params['i(ids)'], DEV, "id")
        vgs_trace = _internal_signed_quantity(device.params['v(vgs)'], DEV, "vgs")
        derivedParams = {}
        derivedParams['fT'] = device.params['ggs']/(2*np.pi*device.params['cgg'])
        derivedParams['gmId'] = np.array(device.params['ggs'], dtype=float)/id_trace
        if step:
            vgs_input_trace = np.linspace(VGS_START_MAG, VGS_STOP_MAG, vgs_trace.size, dtype=float)
        else:
            vgs_input_trace = np.array(vgs_trace, dtype=float)
            vgs_input_trace[np.isfinite(vgs_input_trace) & (np.abs(vgs_input_trace) < 1e-12)] = 0.0
        # Store results in the nested dictionary
        traces_dict[W_v][L_v] = {
            'id': id_trace,
            'gm': np.array(device.params['ggs'], dtype=float),
            'gb': np.array(device.params['gbs'], dtype=float),
            'ft': np.array(derivedParams['fT'], dtype=float),
            'go': np.array(device.params['gdd'], dtype=float),
            'vgs': vgs_trace,
            'vgs_input': vgs_input_trace,
            'gmId': np.array(derivedParams['gmId'], dtype=float),
            'ciss': np.array(device.params['cgg'], dtype=float)
        }
    return traces_dict


def build_id_map_from_traces(traces_dict):
    id_map = {}
    for w_val, l_dict in traces_dict.items():
        id_map[w_val] = {}
        for l_val, trace in l_dict.items():
            id_map[w_val][l_val] = np.array(trace.get("id", []), dtype=float)
    return id_map


def _intended_vgs_series_from_trace(trace, dev, fallback_vgs_series):
    """Return exact VGS sweep inputs, avoiding tiny simulator zero-point residue."""
    explicit = np.array(trace.get("vgs_input", []), dtype=float).reshape(-1)
    if explicit.size:
        out = explicit
    else:
        fallback = np.array(fallback_vgs_series, dtype=float).reshape(-1)
        vgs_start = abs(float(NGSPICE_OP_CFG["vgs_start"]))
        vgs_stop = abs(float(NGSPICE_OP_CFG["vgs_stop"]))
        if fallback.size > 1 and abs(vgs_stop - vgs_start) > 0.0:
            out = np.linspace(vgs_start, vgs_stop, fallback.size, dtype=float)
        else:
            out = fallback
    out = np.array(out, dtype=float).reshape(-1)
    near_zero = np.isfinite(out) & (np.abs(out) < 1e-12)
    out[near_zero] = 0.0
    if _normalize_polarity(dev) == "nch":
        tiny_neg = np.isfinite(out) & (out < 0.0) & (np.abs(out) < 1e-9)
        out[tiny_neg] = 0.0
    return out


def _internal_signed_quantity(values, dev, quantity):
    """
    Convert externally simulated sign conventions into the internal fitting convention.

    Internal convention:
    - NMOS: preserve positive sweep/current values
    - PMOS: store VGS and ID magnitudes as positive values

    External ngspice-facing code may still use negative PMOS gate bias/current where
    needed to realize the proper operating point.
    """
    arr = np.array(values, dtype=float).reshape(-1)
    polarity = _normalize_polarity(dev)
    q = str(quantity).strip().lower()
    if polarity == "pch" and q in ("id", "vgs"):
        arr = np.abs(arr)
    if q == "vgs":
        near_zero = np.isfinite(arr) & (np.abs(arr) < 1e-12)
        arr[near_zero] = 0.0
    return arr


def _spice_signed_id_from_internal(id_value, dev):
    """Map internal current magnitude back to the SPICE-facing sign convention."""
    value = float(id_value)
    if _normalize_polarity(dev) == "pch":
        return -abs(value)
    return abs(value)


def _tokenize_name(text):
    buf = []
    for ch in str(text).lower():
        buf.append(ch if ch.isalnum() else " ")
    return [tok for tok in "".join(buf).split() if tok]


def _extract_subckts(lib_path):
    return _extract_subckts_from_text(
        Path(lib_path).read_text(encoding="utf-8", errors="ignore")
    )


def _extract_subckts_from_text(text):
    subckts = []
    for line in str(text).splitlines():
        s = line.strip()
        if not s:
            continue
        if not s.lower().startswith(".subckt"):
            continue
        parts = s.split()
        if len(parts) >= 2:
            name = parts[1].strip()
            nodes = []
            params = []
            for tok in parts[2:]:
                token = tok.strip()
                if not token:
                    continue
                if "=" in token:
                    params.append(token.split("=", 1)[0].strip().upper())
                else:
                    nodes.append(token)
            subckts.append(
                {
                    "name": name,
                    "nodes": nodes,
                    "params": params,
                    "line": s,
                }
            )
    return subckts


def _polarity_name_score(device_type, name):
    dev = _normalize_polarity(device_type)
    lower = str(name).lower()
    pref = "n" if dev == "nch" else "p"
    opp = "p" if pref == "n" else "n"

    score = 0
    if f"{pref}mos" in lower:
        score += 5
    if f"{pref}ch" in lower:
        score += 4
    if lower.startswith(f"m{pref}"):
        score += 3
    if lower.endswith(pref):
        score += 3
    if f"18{pref}" in lower or f"{pref}18" in lower:
        score += 2

    if f"{opp}mos" in lower:
        score -= 5
    if f"{opp}ch" in lower:
        score -= 4
    if lower.startswith(f"m{opp}"):
        score -= 3
    if lower.endswith(opp):
        score -= 3
    if f"18{opp}" in lower or f"{opp}18" in lower:
        score -= 2
    return score


def _build_ekv_lib_stmt(ekv_lib_file, base_dir):
    """Return a SLiCAP-compatible .lib statement using a relative path when possible."""
    lib_token = spice_path_token(ekv_lib_file, cwd=base_dir)
    return f".lib {lib_token}"


def _write_ekv_noisynullor_probe(filename, title, DEV, EKVlib):
        _ensure_noise_dirs()
        cir_dir = FITTING_WORK_DIR
        cir_dir.mkdir(parents=True, exist_ok=True)
        ekv_ref = EKVlib
        if not _is_embedded_template_spec(ekv_ref):
            ekv_ref = _resolve_noise_lib_path(EKVlib)
        noisy_subckt = _resolve_noisynullor_subckt_name(DEV, ekv_ref)
        id_expr = "{I_D}"
        if _is_embedded_template_spec(ekv_ref):
            template_text = read_template_ekv_lib_text(ekv_ref)
            lib_text = re.sub(r"(?im)^\s*\.end\s*$", "", template_text).rstrip() + "\n"
        else:
            lib_text = _build_ekv_lib_stmt(ekv_ref, cir_dir) + "\n"
        cirText = (
            f'{title}\n'
            f'{lib_text}'
            f'X1 outP outN inP inN {noisy_subckt} ID={id_expr} IG=0 W={{W}} L={{L}} \n'
            f'.param I_D=0 W=0.22e6 L=0.18e6\n'
            f'.end\n'
        )
        with open(cir_dir.joinpath(filename), 'w', encoding='utf-8') as f:
            f.write(cirText)


def createEKVCir(DEV, EKVlib):
        """Create gm-fitting probe from the noisyNullor template path."""
        _write_ekv_noisynullor_probe('MOS.cir', 'EKV model', DEV, EKVlib)


def createEKVNoiseCir(DEV, EKVlib):
        """Compatibility wrapper: create noise probe from the noisyNullor template path."""
        _write_ekv_noisynullor_probe('MOS_noise.cir', 'EKV noise model', DEV, EKVlib)


def createEKVNoisyNullorCir(DEV, EKVlib):
        """Create circuit file for EKV noisyNullor subcircuit."""
        _write_ekv_noisynullor_probe('MOS_noisynullor.cir', 'EKV noisyNullor model', DEV, EKVlib)


def _build_template_noise_keep_params(symbol_names, dev):
    keep_params = []
    for base_name in (
        "I_0",
        "C_OX",
        "N_s",
        "E_CRIT",
        "Theta",
        "CGSO",
        "KF",
        "AF",
        "V_KF",
        "KF_EXP",
        "NoC",
        "f",
    ):
        keep_params.extend(_build_keep_param_candidates(symbol_names, base_name, dev))
    return _dedup_list_keep_order(keep_params)


def _build_template_noise_param_subs(
    symbol_names,
    dev,
    ekv_params,
    include_freq=False,
    include_fit_params=False,
    include_noc=False,
):
    param_subs = {}
    for base_name in ("I_0", "C_OX", "N_s", "E_CRIT", "Theta", "CGSO"):
        if base_name not in ekv_params:
            continue
        for sym in _resolve_matching_symbols(symbol_names, base_name, polarity=dev):
            param_subs[sym] = float(ekv_params[base_name])
    for base_name, target_name in (("I_D", "ID"), ("W", "W"), ("L", "L")):
        for sym in _resolve_matching_symbols(symbol_names, base_name, polarity=dev):
            param_subs[sym] = sp.Symbol(target_name)
    if include_freq:
        for freq_sym in _resolve_matching_symbols(symbol_names, "f", polarity=dev):
            param_subs[freq_sym] = sp.Symbol("FREQ")
    if include_fit_params:
        for base_name in ("KF", "AF", "V_KF", "KF_EXP"):
            for sym in _resolve_matching_symbols(symbol_names, base_name, polarity=dev):
                param_subs[sym] = sp.Symbol(base_name)
    if include_noc:
        for sym in _resolve_matching_symbols(symbol_names, "NoC", polarity=dev):
            param_subs[sym] = sp.Symbol("NoC")
    return param_subs


def _assert_allowed_symbols(expr, allowed_symbols, label):
    actual = sorted(str(sym) for sym in getattr(expr, "free_symbols", set()))
    unexpected = [name for name in actual if name not in set(allowed_symbols)]
    if unexpected:
        raise ValueError(
            f"Template noise expression '{label}' contains unresolved symbols: {unexpected}"
        )


def _build_template_noise_model(DEV='nch', EKVlib=DEFAULT_TEMPLATE_EKV_LIB, ekv_params=None):
    DEV = _normalize_polarity(DEV)
    if not isinstance(ekv_params, dict):
        raise ValueError("ekv_params must be a dict from load_ekv_parameters().")

    required = ["I_0", "N_s", "E_CRIT", "Theta", "C_OX", "CGSO"]
    missing = [k for k in required if k not in ekv_params]
    if missing:
        raise ValueError(f"Missing keys in ekv_params for template noise model: {missing}")

    _ensure_noise_dirs()
    _set_binkley_workdir()
    with suppress_output():
        _ = sl.initProject("BinkleyNoiseTemplateProbe")
        sl.ini.cir_path = str(FITTING_WORK_DIR) + os.sep
        createEKVNoisyNullorCir(DEV, EKVlib)
        cir = sl.makeCircuit('MOS_noisynullor.cir', imgWidth=None)

    raw_gamma = cir.getParValue('Gamma_X1', False)
    raw_ic = cir.getParValue('IC_X1', False)
    raw_gm = cir.getParValue('g_m_X1', False)
    raw_ciss = cir.getParValue('c_iss_X1', False)
    raw_kf = cir.getParValue('K_F_X1', False)
    raw_chi = cir.getParValue('chi_X1', False)

    try:
        raw_flicker_noise = cir.elements['V1_X1'].params['noise']
        raw_thermal_noise = cir.elements['V2_X1'].params['noise']
    except Exception as exc:
        raise ValueError(
            "Failed to read noisyNullor noise-source expressions from template."
        ) from exc

    noise_symbols = _collect_circuit_name_pool(
        cir,
        raw_gamma,
        raw_ic,
        raw_gm,
        raw_ciss,
        raw_kf,
        raw_chi,
        raw_flicker_noise,
        raw_thermal_noise,
    )
    keep_params = _build_template_noise_keep_params(noise_symbols, DEV)

    gamma_expr = expand_expression(cir, raw_gamma, keep_params=keep_params)
    ic_expr = expand_expression(cir, raw_ic, keep_params=keep_params)
    gm_expr = expand_expression(cir, raw_gm, keep_params=keep_params)
    c_iss_expr = expand_expression(cir, raw_ciss, keep_params=keep_params)
    kf_expr = expand_expression(cir, raw_kf, keep_params=keep_params)
    chi_expr = expand_expression(cir, raw_chi, keep_params=keep_params)
    flicker_seed = raw_flicker_noise
    thermal_seed = raw_thermal_noise
    seed_subs = {
        sp.Symbol('K_F_X1'): raw_kf,
        sp.Symbol('chi_X1'): raw_chi,
        sp.Symbol('c_iss_X1'): raw_ciss,
        sp.Symbol('Gamma_X1'): raw_gamma,
        sp.Symbol('g_m_X1'): raw_gm,
    }
    for sym, repl in seed_subs.items():
        flicker_seed = flicker_seed.subs(sym, repl)
        thermal_seed = thermal_seed.subs(sym, repl)
    flicker_expr = expand_expression(cir, flicker_seed, keep_params=keep_params)
    thermal_expr = expand_expression(cir, thermal_seed, keep_params=keep_params)
    noise_symbols.update(
        _collect_symbol_names(
            gamma_expr,
            ic_expr,
            gm_expr,
            c_iss_expr,
            kf_expr,
            chi_expr,
            flicker_expr,
            thermal_expr,
        )
    )

    common_subs = _build_template_noise_param_subs(
        noise_symbols,
        DEV,
        ekv_params,
        include_freq=False,
        include_fit_params=False,
    )
    flicker_subs = _build_template_noise_param_subs(
        noise_symbols,
        DEV,
        ekv_params,
        include_freq=True,
        include_fit_params=True,
    )

    gamma_eval_expr = gamma_expr.subs(common_subs)
    gamma_eval_expr = gamma_eval_expr.subs(
        {
            sym: 1.0
            for sym in _resolve_matching_symbols(noise_symbols, "NoC", polarity=DEV)
        }
    )
    ic_eval_expr = ic_expr.subs(common_subs)
    gm_eval_expr = gm_expr.subs(common_subs)
    c_iss_eval_expr = c_iss_expr.subs(common_subs)
    kf_eval_expr = kf_expr.subs(_build_template_noise_param_subs(
        noise_symbols,
        DEV,
        ekv_params,
        include_freq=False,
        include_fit_params=True,
    ))
    chi_eval_expr = chi_expr.subs(common_subs)
    thermal_eval_expr = thermal_expr.subs(
        _build_template_noise_param_subs(
            noise_symbols,
            DEV,
            ekv_params,
            include_freq=False,
            include_fit_params=False,
            include_noc=True,
        )
    )
    flicker_eval_expr = flicker_expr.subs(flicker_subs)

    _assert_allowed_symbols(gamma_eval_expr, {"ID", "W", "L"}, "Gamma")
    _assert_allowed_symbols(ic_eval_expr, {"ID", "W", "L"}, "IC")
    _assert_allowed_symbols(gm_eval_expr, {"ID", "W", "L"}, "g_m")
    _assert_allowed_symbols(c_iss_eval_expr, {"ID", "W", "L"}, "c_iss")
    _assert_allowed_symbols(kf_eval_expr, {"ID", "W", "L", "KF", "V_KF", "KF_EXP"}, "K_F")
    _assert_allowed_symbols(chi_eval_expr, {"ID", "W", "L"}, "chi")
    _assert_allowed_symbols(thermal_eval_expr, {"ID", "W", "L", "NoC"}, "sv_thermal")
    _assert_allowed_symbols(
        flicker_eval_expr,
        {"ID", "W", "L", "FREQ", "KF", "AF", "V_KF", "KF_EXP"},
        "sv_flicker",
    )

    gamma_func = sp.lambdify([sp.Symbol('ID'), sp.Symbol('W'), sp.Symbol('L')], gamma_eval_expr, 'numpy')
    ic_func = sp.lambdify([sp.Symbol('ID'), sp.Symbol('W'), sp.Symbol('L')], ic_eval_expr, 'numpy')
    gm_func = sp.lambdify([sp.Symbol('ID'), sp.Symbol('W'), sp.Symbol('L')], gm_eval_expr, 'numpy')
    c_iss_func = sp.lambdify([sp.Symbol('ID'), sp.Symbol('W'), sp.Symbol('L')], c_iss_eval_expr, 'numpy')
    kf_func = sp.lambdify(
        [
            sp.Symbol('ID'),
            sp.Symbol('W'),
            sp.Symbol('L'),
            sp.Symbol('KF'),
            sp.Symbol('V_KF'),
            sp.Symbol('KF_EXP'),
        ],
        kf_eval_expr,
        'numpy',
    )
    chi_func = sp.lambdify([sp.Symbol('ID'), sp.Symbol('W'), sp.Symbol('L')], chi_eval_expr, 'numpy')
    thermal_func = sp.lambdify(
        [sp.Symbol('ID'), sp.Symbol('W'), sp.Symbol('L'), sp.Symbol('NoC')],
        thermal_eval_expr,
        'numpy',
    )
    flicker_func = sp.lambdify(
        [
            sp.Symbol('ID'),
            sp.Symbol('W'),
            sp.Symbol('L'),
            sp.Symbol('FREQ'),
            sp.Symbol('KF'),
            sp.Symbol('AF'),
            sp.Symbol('V_KF'),
            sp.Symbol('KF_EXP'),
        ],
        flicker_eval_expr,
        'numpy',
    )

    return {
        "Gamma": gamma_expr,
        "IC": ic_expr,
        "g_m": gm_expr,
        "c_iss": c_iss_expr,
        "K_F": kf_expr,
        "chi": chi_expr,
        "sv_thermal": thermal_expr,
        "sv_flicker": flicker_expr,
        "eval_gamma": gamma_func,
        "eval_ic": ic_func,
        "eval_gm": gm_func,
        "eval_ciss": c_iss_func,
        "eval_kf": kf_func,
        "eval_chi": chi_func,
        "eval_thermal": thermal_func,
        "eval_flicker": flicker_func,
    }


def build_noise_formula_thermal_evaluator(DEV='nch', EKVlib=DEFAULT_TEMPLATE_EKV_LIB, ekv_params=None):
    """
    Build evaluator for template-driven thermal noise formula used in flicker fitting.
    """
    model = _build_template_noise_model(DEV=DEV, EKVlib=EKVlib, ekv_params=ekv_params)
    thermal_func = model["eval_thermal"]

    def _eval_formula(id_val, w_val, l_val, noc=1.0):
        try:
            thermal = float(thermal_func(id_val, w_val, l_val, noc))
        except Exception:
            return np.nan
        if not np.isfinite(thermal):
            return np.nan
        return thermal

    return _eval_formula

def findSolution(problem, n_gen=FITTING_CONTROLS["stage1_n_gen"]):
    stage1_cfg = OPTIMIZER_CFG["stage1"]
    sampling = LHS()
    algorithm = NSGA2(
        pop_size=stage1_cfg["pop_size"],
        n_offsprings=stage1_cfg["n_offsprings"],
        sampling=sampling,
        crossover=SBX(prob=stage1_cfg["crossover_prob"], eta=stage1_cfg["sbx_eta"]),
        mutation=PM(eta=stage1_cfg["pm_eta"]),
        eliminate_duplicates=True
    )

    res = _run_minimize_with_indented_stdout(
        problem,
        algorithm,
        ('n_gen', n_gen),
        seed=stage1_cfg["seed"],
        verbose=True,
    )

    optimal_solutions = np.atleast_2d(np.array(res.X, dtype=float))
    optimal_objectives = np.atleast_2d(np.array(res.F, dtype=float))
    errors_params = optimal_objectives[:, :problem.n_obj]

    combined_error = np.sqrt(np.sum(np.square(errors_params), axis=1))

    raw_weights = np.array(stage1_cfg["obj_weights"], dtype=float).reshape(-1)
    if raw_weights.size < problem.n_obj:
        raw_weights = np.pad(raw_weights, (0, problem.n_obj - raw_weights.size), constant_values=1.0)
    raw_weights = raw_weights[:problem.n_obj]
    if raw_weights.size != problem.n_obj or np.any(~np.isfinite(raw_weights)) or np.sum(np.abs(raw_weights)) <= 0:
        raw_weights = np.ones(problem.n_obj, dtype=float)
    weights = np.abs(raw_weights) / np.sum(np.abs(raw_weights))
    weighted_combined_error = np.sum(weights * errors_params, axis=1)

    min_weighted_idx = int(np.argmin(weighted_combined_error))
    best_idx = min_weighted_idx

    tiebreak_enable = bool(stage1_cfg.get("tiebreak_enable", True))
    tiebreak_rel_tol = max(float(stage1_cfg.get("tiebreak_rel_tol", 0.02)), 0.0)
    tiebreak_top_k = max(int(stage1_cfg.get("tiebreak_top_k", 5)), 1)
    tiebreak_mode = str(stage1_cfg.get("tiebreak_vgs_error_mode", "abs")).strip().lower()
    tiebreak_rel_eps = max(float(stage1_cfg.get("tiebreak_rel_eps", 1e-3)), 1e-12)

    selected_vgs_rmse = np.nan
    if tiebreak_enable:
        best_weighted = float(weighted_combined_error[min_weighted_idx])
        threshold = best_weighted * (1.0 + tiebreak_rel_tol) + 1e-15
        candidate_idx = np.where(weighted_combined_error <= threshold)[0]
        if candidate_idx.size == 0:
            candidate_idx = np.array([min_weighted_idx], dtype=int)
        order_local = np.argsort(weighted_combined_error[candidate_idx])
        candidate_idx = candidate_idx[order_local][:tiebreak_top_k]

        vgs_scores = []
        for idx in candidate_idx:
            score = problem.compute_vgs_rmse(
                optimal_solutions[idx],
                error_mode=tiebreak_mode,
                rel_eps=tiebreak_rel_eps,
            )
            vgs_scores.append((int(idx), float(score)))
        if vgs_scores:
            best_idx = min(vgs_scores, key=lambda x: x[1])[0]
            selected_vgs_rmse = dict(vgs_scores).get(best_idx, np.nan)

    best_solution = optimal_solutions[best_idx]

    if problem.has_beta:
        beta_best = best_solution[5]
    else:
        beta_best = None
    if problem.has_beta:
        _print_terminal_item("beta", f"{beta_best:.6e}")
    weight_text = ", ".join(
        f"{name}={weight:.4f}"
        for name, weight in zip(["gm"][:problem.n_obj], weights)
    )
    _print_terminal_subsection("Stage 1a summary")
    _print_terminal_item(f"Objective weights ({', '.join(['gm'][:problem.n_obj])})", weight_text)
    _print_terminal_item("Weighted combined error (selected)", f"{weighted_combined_error[best_idx]:.6f}")
    _print_terminal_item("Euclidean distance error (selected)", f"{combined_error[best_idx]:.6f}")
    if np.isfinite(selected_vgs_rmse):
        unit = "relative" if tiebreak_mode == "relative" else "V"
        _print_terminal_item(
            f"VGS tie-break score (mode={tiebreak_mode}, rel_tol={tiebreak_rel_tol:.4g}, top_k={tiebreak_top_k})",
            f"{selected_vgs_rmse:.6e} [{unit}]",
        )

    return best_solution


def refine_vgs_with_vth_beta(
    w_values,
    l_values,
    traces_dict,
    V_GS_expr,
    base_solution_stage1a,
    device_type='nch',
    valid_wl=None,
    maxiter=None,
    tox_info=None,
):
    """Stage 1b: refine Vth/beta_1 against BSIM VGS samples while keeping gm-core params fixed."""
    device_type = _normalize_polarity(device_type)
    tox_value = _tox_value_from_info(tox_info)
    c_ox_value = _cox_from_tox_value(tox_value)
    base_solution_stage1a = np.array(base_solution_stage1a, dtype=float).reshape(-1)
    if base_solution_stage1a.size != 4:
        raise ValueError("Stage 1b expects Stage 1a solution [Theta, u_0, E_CRIT, N_s].")

    symbol_names = [str(sym) for sym in V_GS_expr.free_symbols]
    sym_l = _resolve_symbol_name(symbol_names, "L", device_type)
    sym_w = _resolve_symbol_name(symbol_names, "W", device_type)
    sym_id = _resolve_symbol_name(symbol_names, "I_D", device_type)
    sym_theta = _resolve_symbol_name(symbol_names, "Theta", device_type)
    sym_i0 = _resolve_symbol_name(symbol_names, "I_0", device_type, required=False)
    sym_u0 = _resolve_symbol_name(symbol_names, "u_0", device_type, required=False)
    sym_cox = _resolve_symbol_name(symbol_names, "C_OX", device_type, required=False)
    sym_tox = _resolve_symbol_name(symbol_names, "TOX", device_type, required=False)
    sym_e_crit = _resolve_symbol_name(symbol_names, "E_CRIT", device_type)
    sym_ns = _resolve_symbol_name(symbol_names, "N_s", device_type)
    sym_vth = _resolve_symbol_name(symbol_names, "Vth", device_type, required=False)
    sym_beta = _resolve_symbol_name(symbol_names, "beta", device_type, required=False)

    if sym_vth is None and sym_beta is None:
        return np.array(base_solution_stage1a, dtype=float), None, None

    all_symbols = sorted(V_GS_expr.free_symbols, key=lambda x: str(x))
    vgs_func = sp.lambdify(all_symbols, V_GS_expr, modules=['numpy', {'sqrt': np.sqrt}])

    polarity_key = _normalize_polarity(device_type)
    defaults_key = "NMOS" if polarity_key == "nch" else "PMOS"
    bounds_mode = "with_beta" if sym_beta is not None else "no_beta"
    stage1_bounds = FITTING_CFG["bounds"]["stage1"][polarity_key][bounds_mode]
    full_xl = np.array(stage1_bounds["xl"], dtype=float)
    full_xu = np.array(stage1_bounds["xu"], dtype=float)
    default_vth = float(0.5 * (full_xl[4] + full_xu[4])) if sym_vth is not None else 0.0
    default_beta = float(POLARITY_DEFAULTS[defaults_key].get("BETA", 1.0))

    search_bounds = []
    if sym_vth is not None:
        search_bounds.append((float(full_xl[4]), float(full_xu[4])))
    if sym_beta is not None:
        search_bounds.append((float(full_xl[5]), float(full_xu[5])))

    wl_pairs = (
        [(float(W), float(L)) for W, L in valid_wl]
        if valid_wl is not None
        else [
            (float(W), float(L))
            for W in np.array(w_values, dtype=float).reshape(-1)
            for L in np.array(l_values, dtype=float).reshape(-1)
        ]
    )

    def _build_args(vth_val, beta_val, W, L, I_D):
        u0_val = float(base_solution_stage1a[1])
        ns_val = float(base_solution_stage1a[3])
        param_values = {
            sym_l: L,
            sym_w: W,
            sym_id: I_D,
        }
        _assign_matching_symbol_values(param_values, symbol_names, "Theta", float(base_solution_stage1a[0]), polarity=device_type)
        _assign_matching_symbol_values(param_values, symbol_names, "E_CRIT", float(base_solution_stage1a[2]), polarity=device_type)
        _assign_matching_symbol_values(param_values, symbol_names, "N_s", ns_val, polarity=device_type)
        _assign_matching_symbol_values(param_values, symbol_names, "u_0", u0_val, polarity=device_type)
        if sym_i0 is not None:
            _assign_matching_symbol_values(
                param_values,
                symbol_names,
                "I_0",
                _i0_from_u0_ns_cox(u0_val, ns_val, c_ox_value),
                polarity=device_type,
            )
        _assign_matching_symbol_values(param_values, symbol_names, "C_OX", c_ox_value, polarity=device_type)
        _assign_matching_symbol_values(param_values, symbol_names, "TOX", tox_value, polarity=device_type)
        _assign_matching_symbol_values(param_values, symbol_names, "Vth", float(vth_val), polarity=device_type)
        _assign_matching_symbol_values(param_values, symbol_names, "beta", float(beta_val), polarity=device_type)
        args = []
        for sym in all_symbols:
            sym_name = str(sym)
            if sym_name not in param_values:
                raise ValueError(f"Unknown symbol: {sym_name}")
            args.append(param_values[sym_name])
        return args

    def _objective(x):
        idx = 0
        vth_val = default_vth
        beta_val = default_beta
        if sym_vth is not None:
            vth_val = float(x[idx])
            idx += 1
        if sym_beta is not None:
            beta_val = float(x[idx])

        sq_errors = []
        for W, L in wl_pairs:
            traces = _lookup_trace_bucket(traces_dict, W, L)
            if not traces:
                continue
            for id_val, vgs_meas in zip(traces['id'], traces['vgs']):
                try:
                    pred = float(vgs_func(*_build_args(vth_val, beta_val, W, L, id_val)))
                except Exception:
                    continue
                if not np.isfinite(pred) or not np.isfinite(vgs_meas):
                    continue
                sq_errors.append((pred - float(vgs_meas)) ** 2)

        if not sq_errors:
            return 1e12
        return float(np.sqrt(np.mean(sq_errors)))

    result = differential_evolution(
        _objective,
        bounds=search_bounds,
        strategy="best1bin",
        maxiter=maxiter if maxiter is not None else 16,
        popsize=8,
        seed=OPTIMIZER_CFG["stage1"].get("seed", 1),
        polish=True,
        updating="deferred",
    )

    idx = 0
    refined_vth = default_vth
    refined_beta = default_beta
    if sym_vth is not None:
        refined_vth = float(result.x[idx])
        idx += 1
    if sym_beta is not None:
        refined_beta = float(result.x[idx])

    final_solution = np.array(
        list(base_solution_stage1a[:4]) + [refined_vth] + ([refined_beta] if sym_beta is not None else []),
        dtype=float,
    )
    return final_solution, float(result.fun), result

def findSolutionCiss(problem, n_gen=FITTING_CONTROLS["stage2_n_gen"]):
    """Find solution for Ciss fitting (single objective optimization)"""
    stage2_cfg = OPTIMIZER_CFG["stage2"]
    sampling = LHS()

    algorithm = GA(
        pop_size=stage2_cfg["pop_size"],
        sampling=sampling,
        crossover=SBX(prob=stage2_cfg["crossover_prob"], eta=stage2_cfg["sbx_eta"]),
        mutation=PM(eta=stage2_cfg["pm_eta"]),
        eliminate_duplicates=True
    )

    res = _run_minimize_with_indented_stdout(
        problem,
        algorithm,
        ('n_gen', n_gen),
        seed=stage2_cfg["seed"],
        verbose=True,
    )

    best_solution = res.X
    best_objective = res.F

    _print_terminal_subsection("Stage 2 optimizer result")
    _print_terminal_item("C_OX", f"{problem.c_ox_value:.6e} (derived from TOX)")
    _print_terminal_item("CGSO", f"{best_solution[0]:.6e}")
    _print_terminal_item("Ciss RMSE error", f"{best_objective[0]:.6f}")

    return best_solution

def _problem_wl_pairs(problem):
    pairs = list(getattr(problem, "valid_wl", []) or [])
    if pairs:
        return [(float(W), float(L)) for W, L in pairs]
    out = []
    for W in getattr(problem, "w_values", []):
        for L in getattr(problem, "l_values", []):
            out.append((float(W), float(L)))
    return out

def generate_ciss_predictions(best_solution_stage2, problem2):
    """Generate Ciss predictions using Stage 2 solution"""
    predictions = {}

    CGSO_best, = best_solution_stage2
    fitting_vals = [CGSO_best]

    for W, L in _problem_wl_pairs(problem2):
        predictions.setdefault(W, {})
        traces = _lookup_trace_bucket(problem2.traces_dict, W, L)
        if not traces:
            continue

        id_data = traces['id']
        ciss_data = traces['ciss']

        ciss_pred = []

        for id_val in id_data:
            try:
                func_args = problem2._build_args(fitting_vals, W, L, id_val)
                ciss_val = problem2.c_iss_func(*func_args)
                ciss_pred.append(ciss_val)
            except Exception as e:
                ciss_pred.append(None)

        # Filter valid indices
        valid_indices = [i for i in range(len(id_data)) if ciss_pred[i] is not None]

        valid_id = [id_data[i] for i in valid_indices]
        valid_ciss_pred = [ciss_pred[i] for i in valid_indices]
        valid_ciss_data = [ciss_data[i] for i in valid_indices]

        predictions[W][L] = {
            'id': valid_id,
            'ciss_pred': valid_ciss_pred,
            'ciss_data': valid_ciss_data
        }

    return predictions

def calculate_ciss_error_metrics(predictions, problem2):
    """Calculate Ciss error metrics for each W,L combination"""
    error_metrics = {}

    for W, L in _problem_wl_pairs(problem2):
        if W not in predictions or L not in predictions[W]:
            continue
        error_metrics.setdefault(W, {})
        pred = predictions[W][L]

        pred_values = pred['ciss_pred']
        data_values = pred['ciss_data']

        metrics = {}
        metrics['ciss_rmse'] = calculate_relative_rmse(pred_values, data_values)
        metrics['ciss_mape'] = calculate_mape(pred_values, data_values)
        metrics['ciss_mae'] = calculate_mae(pred_values, data_values)

        error_metrics[W][L] = metrics

    return error_metrics

def resultCissParam(best_solution_stage2, DEV, problem2):
    """Display Stage 2 Ciss fitting results with error metrics"""
    C_OX_best = problem2.c_ox_value
    CGSO_best, = best_solution_stage2

    _print_terminal_subsection("Stage 2 fitted parameters")
    _print_terminal_item("C_OX", f"{C_OX_best:.6e} (derived from TOX)")
    _print_terminal_item("CGSO", f"{CGSO_best:.6e}")

    # Generate predictions and calculate error metrics
    predictions = generate_ciss_predictions(best_solution_stage2, problem2)
    error_metrics = calculate_ciss_error_metrics(predictions, problem2)

    # Print error summary
    _print_terminal_subsection("Ciss error metrics summary")
    print(f"  {'W (um)':10} {'L (um)':10} {'Ciss RMSE (%)':18} {'Ciss MAPE (%)':18}")
    print(f"  {'-' * 60}")

    for W, L in _problem_wl_pairs(problem2):
        if W not in error_metrics or L not in error_metrics[W]:
            continue
        metrics = error_metrics[W][L]
        w_str = f"{W*1e6:.1f}"
        l_str = f"{L*1e6:.3f}"
        rmse = metrics['ciss_rmse'] * 100
        mape = metrics['ciss_mape']
        print(f"  {w_str:10} {l_str:10} {rmse:18.2f} {mape:18.2f}")

    # Overall assessment
    all_ciss_rmse = [metrics['ciss_rmse'] for W in error_metrics for metrics in error_metrics[W].values()]
    all_ciss_mape = [metrics['ciss_mape'] for W in error_metrics for metrics in error_metrics[W].values()]

    avg_ciss_rmse = np.mean(all_ciss_rmse)
    avg_ciss_mape = np.mean(all_ciss_mape)

    _print_terminal_item("Average Ciss RMSE across all sizes", f"{avg_ciss_rmse*100:.2f}%")
    _print_terminal_item("Average Ciss MAPE across all sizes", f"{avg_ciss_mape:.2f}%")

def calculate_relative_rmse(predicted, measured):
    """Calculate relative RMSE"""
    return np.sqrt(np.mean([((p-m)/m)**2 for p, m in zip(predicted, measured)]))

def calculate_mape(predicted, measured):
    """Calculate Mean Absolute Percentage Error"""
    return np.mean([np.abs((p-m)/m)*100 for p, m in zip(predicted, measured)])

def calculate_mae(predicted, measured):
    """Calculate Mean Absolute Error"""
    return np.mean([np.abs(p-m) for p, m in zip(predicted, measured)])

def calculate_rmse(predicted, measured):
    """Calculate absolute RMSE"""
    return np.sqrt(np.mean([(p-m)**2 for p, m in zip(predicted, measured)]))

def generate_predictions(best_solution, problem):
    """Generate predictions using best solution"""
    predictions = {}

    # Extract parameters based on whether beta is present
    Theta_best = best_solution[0]
    u_0_best = best_solution[1]
    E_CRIT_best = best_solution[2]
    N_s_best = best_solution[3]
    Vth_best = best_solution[4]

    if problem.has_beta:
        beta_best = best_solution[5]
        fitting_vals = [Theta_best, u_0_best, E_CRIT_best, N_s_best, Vth_best, beta_best]
    else:
        fitting_vals = [Theta_best, u_0_best, E_CRIT_best, N_s_best, Vth_best]

    for W, L in _problem_wl_pairs(problem):
        predictions.setdefault(W, {})
        traces = _lookup_trace_bucket(problem.traces_dict, W, L)
        if not traces:
            continue

        id_data = traces['id']
        gm_data = traces['gm']
        vgs_data = traces['vgs']

        gm_pred = []
        vgs_pred = []

        for id_val in id_data:
            try:
                func_args = problem._build_args(fitting_vals, W, L, id_val)

                gm_val = problem.g_m_func(*func_args)
                vgs_val = problem.vgs_func(*func_args)

                gm_pred.append(gm_val)
                vgs_pred.append(vgs_val)
            except Exception as e:
                gm_pred.append(None)
                vgs_pred.append(None)

        # Filter valid indices
        valid_indices = [i for i in range(len(id_data))
                        if gm_pred[i] is not None and vgs_pred[i] is not None]

        valid_id = [id_data[i] for i in valid_indices]
        valid_gm_pred = [gm_pred[i] for i in valid_indices]
        valid_vgs_pred = [vgs_pred[i] for i in valid_indices]

        valid_gm_data = [gm_data[i] for i in valid_indices]
        valid_vgs_data = [vgs_data[i] for i in valid_indices]

        predictions[W][L] = {
            'id': valid_id,
            'gm_pred': valid_gm_pred,
            'vgs_pred': valid_vgs_pred,
            'gm_data': valid_gm_data,
            'vgs_data': valid_vgs_data
        }

    return predictions

def calculate_error_metrics(predictions, problem):
    """Calculate error metrics for each W,L combination"""
    error_metrics = {}
    rel_params = ['gm']
    raw_weights = np.array(OPTIMIZER_CFG["stage1"].get("obj_weights", [1.0]), dtype=float).reshape(-1)
    if raw_weights.size < len(rel_params):
        raw_weights = np.pad(raw_weights, (0, len(rel_params) - raw_weights.size), constant_values=1.0)
    raw_weights = raw_weights[:len(rel_params)]
    if (not np.all(np.isfinite(raw_weights))) or np.all(raw_weights <= 0):
        raw_weights = np.ones(len(rel_params), dtype=float)
    weight_sum = float(np.sum(raw_weights))
    norm_weights = raw_weights / weight_sum if weight_sum > 0 else np.ones(len(rel_params), dtype=float) / len(rel_params)

    for W, L in _problem_wl_pairs(problem):
        if W not in predictions or L not in predictions[W]:
            continue
        error_metrics.setdefault(W, {})
        pred = predictions[W][L]

        metrics = {}

        for param in rel_params:
            pred_values = pred[f'{param}_pred']
            data_values = pred[f'{param}_data']

            metrics[f'{param}_rmse'] = calculate_relative_rmse(pred_values, data_values)
            metrics[f'{param}_mape'] = calculate_mape(pred_values, data_values)
            metrics[f'{param}_mae'] = calculate_mae(pred_values, data_values)

        vgs_pred_values = pred['vgs_pred']
        vgs_data_values = pred['vgs_data']
        metrics['vgs_abs_rmse'] = calculate_rmse(vgs_pred_values, vgs_data_values)
        metrics['vgs_abs_mae'] = calculate_mae(vgs_pred_values, vgs_data_values)

        # Combined errors use gm only. vgs stays as a separate diagnostic.
        rmse_values = [metrics[f'{param}_rmse'] for param in rel_params]
        mape_values = [metrics[f'{param}_mape'] for param in rel_params]
        metrics['combined_rmse'] = float(np.sum(norm_weights * np.array(rmse_values, dtype=float)))
        metrics['combined_mape'] = float(np.sum(norm_weights * np.array(mape_values, dtype=float)))
        metrics['combined_weights'] = {
            param: float(weight) for param, weight in zip(rel_params, norm_weights)
        }

        error_metrics[W][L] = metrics

    return error_metrics

def resultOPParm(best_solution, DEV, problem):
    Theta_best = best_solution[0]
    u_0_best = best_solution[1]
    E_CRIT_best = best_solution[2]
    N_s_best = best_solution[3]
    Vth_best = best_solution[4]
    C_OX_best = problem.c_ox_value
    I_0_best = _i0_from_u0_ns_cox(u_0_best, N_s_best, C_OX_best)

    if problem.has_beta:
        beta_best = best_solution[5]
    else:
        beta_best = None

    _print_terminal_item("Theta", f"{Theta_best:.6e}")
    _print_terminal_item("u_0", f"{u_0_best:.6e}")
    _print_terminal_item("I_0", f"{I_0_best:.6e} (derived from u_0, N_s, C_OX)")
    _print_terminal_item("E_CRIT", f"{E_CRIT_best:.6e}")
    _print_terminal_item("N_s", f"{N_s_best:.6f}")
    _print_terminal_item("Vth", f"{Vth_best:.6e}")

    # Generate predictions and calculate error metrics
    predictions = generate_predictions(best_solution, problem)
    error_metrics = calculate_error_metrics(predictions, problem)

    # Print error summary
    weight_info = next(
        (
            metrics.get('combined_weights')
            for W in error_metrics
            for metrics in error_metrics[W].values()
            if metrics.get('combined_weights')
        ),
        {},
    )
    gm_w = float(weight_info.get('gm', 0.5))
    _print_terminal_subsection("GM error metrics summary")
    _print_terminal_item("Weighted GM percentages use Stage1 selection weights", f"gm={gm_w:.4f}")
    print(
        f"{'W (um)':10} {'L (um)':10} {'Weighted RMSE (%)':18} "
        f"{'Weighted MAPE (%)':18} {'VGS abs RMSE (V)':18} {'VGS abs MAE (V)':18}"
    )
    print("-" * 96)

    for W, L in _problem_wl_pairs(problem):
        if W not in error_metrics or L not in error_metrics[W]:
            continue
        metrics = error_metrics[W][L]
        w_str = f"{W*1e6:.1f}"
        l_str = f"{L*1e6:.3f}"
        rmse = metrics['combined_rmse'] * 100
        mape = metrics['combined_mape']
        vgs_rmse = metrics['vgs_abs_rmse']
        vgs_mae = metrics['vgs_abs_mae']
        print(f"{w_str:10} {l_str:10} {rmse:18.2f} {mape:18.2f} {vgs_rmse:18.6e} {vgs_mae:18.6e}")

    # Overall assessment
    all_combined_rmse = [metrics['combined_rmse'] for W in error_metrics for metrics in error_metrics[W].values()]
    all_combined_mape = [metrics['combined_mape'] for W in error_metrics for metrics in error_metrics[W].values()]
    all_vgs_rmse = [metrics['vgs_abs_rmse'] for W in error_metrics for metrics in error_metrics[W].values()]
    all_vgs_mae = [metrics['vgs_abs_mae'] for W in error_metrics for metrics in error_metrics[W].values()]

    avg_combined_rmse = np.mean(all_combined_rmse)
    avg_combined_mape = np.mean(all_combined_mape)
    avg_vgs_rmse = np.mean(all_vgs_rmse)
    avg_vgs_mae = np.mean(all_vgs_mae)

    _print_terminal_item("Average weighted RMSE across all sizes", f"{avg_combined_rmse*100:.2f}%")
    _print_terminal_item("Average weighted MAPE across all sizes", f"{avg_combined_mape:.2f}%")
    _print_terminal_item("Average VGS abs RMSE across all sizes", f"{avg_vgs_rmse:.6e} V")
    _print_terminal_item("Average VGS abs MAE across all sizes", f"{avg_vgs_mae:.6e} V")

def gmfitting(DEV='nch', LIB=None, EKVlib=DEFAULT_TEMPLATE_EKV_LIB,
              Lmin=FITTING_CFG["gm"]["Lmin"], Lmax=FITTING_CFG["gm"]["Lmax"],
              Wmin=FITTING_CFG["gm"]["Wmin"], Wmax=FITTING_CFG["gm"]["Wmax"],
              gridnumL=FITTING_CONTROLS["grid_num"], gridnumW=FITTING_CONTROLS["grid_num"],
              Npts=FITTING_CFG["gm"]["Npts"],
              stage1_n_gen=FITTING_CONTROLS["stage1_n_gen"],
              stage2_n_gen=FITTING_CONTROLS["stage2_n_gen"],
              model_name=None, corner_name=None, param_tag=None, signature_meta=None,
              progress_cb=None, tox_info=None):
    """Two-stage EKV model fitting: Stage 1 (gm + vgs tie-break) -> Stage 2 (ciss)

    Parameters:
    -----------
    DEV : str - Device type ('nch' or 'pch')
    LIB : str - BSIM library path
    EKVlib : str - EKV library filename
    Lmin, Lmax : float - Min/max channel length (m)
    Wmin, Wmax : float - Min/max channel width (m)
    gridnumL, gridnumW : int - Number of grid points
    Npts : int - Number of bias points per device

    Returns:
    --------
    best_solution_stage1 : array - Stage 1 fitted parameters
    best_solution_stage2 : array - Stage 2 fitted parameters [CGSO]
    """

    DEV = _normalize_polarity(DEV)
    model_name = model_name or DEV
    corner_name = corner_name or "TT"
    param_tag = param_tag or DEV
    tox_value = _tox_value_from_info(tox_info)

    L_values, W_values, fitting_range = _geometry_grid_from_fitting_range(
        Lmin, Lmax, Wmin, Wmax, gridnumL, gridnumW
    )
    wl_ratio_min = float(FITTING_CFG["gm"].get("wl_ratio_min", 1.0))
    valid_wl = build_valid_wl_pairs(
        W_values,
        L_values,
        strict_gt=True,
        wl_ratio_min=wl_ratio_min,
    )
    if not valid_wl:
        raise ValueError(
            f"No valid geometry pairs satisfy W > {wl_ratio_min:g}*L for gmfitting. "
            f"Check ranges: W=[{Wmin:.3e},{Wmax:.3e}], L=[{Lmin:.3e},{Lmax:.3e}]."
        )
    valid_wl = _filter_valid_wl_by_fitting_range(valid_wl, fitting_range)
    if not valid_wl:
        pref = fitting_range.get("effective")
        raise ValueError(
            "Fitting range produced no valid gm fitting pairs after W/L filtering. "
            f"Fitting range {_format_wl_range(pref['Lmin'], pref['Lmax'], pref['Wmin'], pref['Wmax'])}; "
            f"Auto {_format_wl_range(Lmin, Lmax, Wmin, Wmax)}."
        )
    effective_range = _effective_range_from_pairs(valid_wl)
    _print_terminal_section("GM fitting device selection")
    _print_terminal_item("Auto range", _format_wl_range(Lmin, Lmax, Wmin, Wmax))
    _print_terminal_item(
        "Fitting range",
        _format_wl_range(
            fitting_range["effective"]["Lmin"],
            fitting_range["effective"]["Lmax"],
            fitting_range["effective"]["Wmin"],
            fitting_range["effective"]["Wmax"],
        ),
    )
    _print_terminal_item("Total combinations", len(W_values) * len(L_values))
    _print_terminal_item(f"Valid (W>{wl_ratio_min:g}*L)", len(valid_wl))
    if effective_range is not None:
        _print_terminal_item(
            "Effective range",
            _format_wl_range(
                effective_range["Lmin"],
                effective_range["Lmax"],
                effective_range["Wmin"],
                effective_range["Wmax"],
            ),
        )

    _ensure_noise_dirs()
    _set_binkley_workdir()
    if _ngspice_exe is None:
        raise FileNotFoundError("ngspice executable not found. Set NGSPICE_EXE or add ngspice to PATH.")
    LIB = _require_explicit_bsim_lib_stmt(LIB, "gmfitting")
    LIB = _as_spice_lib_stmt(LIB)

    # Get NGSPICE simulation results (includes ciss data)
    _print_terminal_section("Collecting NGSPICE simulation data")
    traces_dict = getNgspiceResult(
        W_values,
        L_values,
        LIB,
        DEV,
        Npts,
        model_name=model_name,
        valid_wl=valid_wl,
    )
    id_map = build_id_map_from_traces(traces_dict)
    traces_cache_path = _save_traces_cache(param_tag, traces_dict, source_lib=LIB)
    _print_terminal_item("Saved traces cache", format_display_path(traces_cache_path))

    # Initialize EKV circuit
    with suppress_output():
        prj = sl.initProject(f"BinkleyFitting")
        sl.ini.cir_path = str(FITTING_WORK_DIR) + os.sep
        createEKVCir(DEV, EKVlib)
        cir = sl.makeCircuit('MOS.cir', imgWidth=None)

    # Extract expressions from EKV model. Preserve the semantic parameters that
    # remain active in the new TOX/u_0 formulation; otherwise SLiCAP can fold
    # them into the embedded template defaults before the optimizer sees them.
    raw_g_m = cir.getParValue('g_m_X1', False)
    raw_vgs = cir.getParValue('V_GS_X1', False)
    raw_c_iss = cir.getParValue('c_iss_X1', False)
    circuit_names = _collect_circuit_name_pool(cir, raw_g_m, raw_vgs, raw_c_iss)
    stage1_keep_params = []
    for base_name in ("Theta", "u_0", "E_CRIT", "N_s", "Vth", "beta", "TOX"):
        stage1_keep_params.extend(_build_keep_param_candidates(circuit_names, base_name, DEV))
    stage1_keep_params = _dedup_list_keep_order(stage1_keep_params)
    g_m = expand_expression(cir, 'g_m_X1', keep_params=stage1_keep_params)
    V_GS = expand_expression(cir, 'V_GS_X1', keep_params=stage1_keep_params)
    g_m = _substitute_expression_params(g_m, DEV, {"TOX": tox_value})
    V_GS = _substitute_expression_params(V_GS, DEV, {"TOX": tox_value})

    # For Stage 2: C_OX is expanded and fixed by TOX; only CGSO is fitted.
    stage2_keep_params = []
    for base_name in ("Theta", "u_0", "E_CRIT", "N_s", "Vth", "beta", "TOX", "CGSO"):
        stage2_keep_params.extend(_build_keep_param_candidates(circuit_names, base_name, DEV))
    stage2_keep_params = _dedup_list_keep_order(stage2_keep_params)
    c_iss = expand_expression(cir, 'c_iss_X1', keep_params=stage2_keep_params)
    c_iss = _substitute_expression_params(c_iss, DEV, {"TOX": tox_value})

    defaults_key = "NMOS" if DEV == "nch" else "PMOS"
    stage1_bounds_no_beta = FITTING_CFG["bounds"]["stage1"][DEV]["no_beta"]
    stage1_defaults = {
        "Vth": float(0.5 * (
            float(stage1_bounds_no_beta["xl"][4]) + float(stage1_bounds_no_beta["xu"][4])
        )),
        "beta": float(POLARITY_DEFAULTS[defaults_key].get("BETA", 1.0)),
    }
    g_m_stage1a = _substitute_expression_params(g_m, DEV, stage1_defaults)
    V_GS_stage1a = _substitute_expression_params(V_GS, DEV, stage1_defaults)

    # ========== Stage 1a: Fit gm core ==========
    _print_terminal_section("Stage 1a: fitting gm core parameters")

    _emit_progress(progress_cb, "gm_vgs", "start", None)
    try:
        problem1_stage1a = MultiDimensionEKVFittingProblem(
            W_values,
            L_values,
            traces_dict,
            g_m_stage1a,
            V_GS_stage1a,
            DEV,
            valid_wl=valid_wl,
            tox_info=tox_info,
        )
        best_solution_stage1a = findSolution(problem1_stage1a, n_gen=stage1_n_gen)

        _print_terminal_section("Stage 1b: refining V_GS with Vth + beta")
        stage1b_iters = max(10, min(40, int(stage1_n_gen) // 4 if int(stage1_n_gen) > 0 else 16))
        best_solution_stage1, stage1b_vgs_rmse, stage1b_result = refine_vgs_with_vth_beta(
            W_values,
            L_values,
            traces_dict,
            V_GS,
            best_solution_stage1a,
            DEV,
            valid_wl=valid_wl,
            maxiter=stage1b_iters,
            tox_info=tox_info,
        )
        if stage1b_vgs_rmse is not None:
            _print_terminal_item("Stage 1b VGS abs RMSE", f"{stage1b_vgs_rmse:.6e} V")
        if stage1b_result is not None:
            _print_optimizer_summary("Stage 1b", stage1b_result, polish=True)

        problem1 = MultiDimensionEKVFittingProblem(
            W_values,
            L_values,
            traces_dict,
            g_m,
            V_GS,
            DEV,
            valid_wl=valid_wl,
            tox_info=tox_info,
        )

        # Display Stage 1 results using the post-refinement parameter set.
        resultOPParm(best_solution_stage1, DEV, problem1)
    except Exception as exc:
        _emit_progress(progress_cb, "gm_vgs", "fail", exc)
        raise
    _emit_progress(progress_cb, "gm_vgs", "success", None)

    # ========== Stage 2: Fit ciss using Stage 1 results ==========
    _print_terminal_section("Stage 2: fitting ciss (CGSO; C_OX fixed by TOX)")

    _emit_progress(progress_cb, "ciss", "start", None)
    try:
        problem2 = CissFittingProblem(
            W_values,
            L_values,
            traces_dict,
            c_iss,
            best_solution_stage1,
            DEV,
            valid_wl=valid_wl,
            tox_info=tox_info,
        )
        best_solution_stage2 = findSolutionCiss(problem2, n_gen=stage2_n_gen)

        # Display Stage 2 results with error metrics
        resultCissParam(best_solution_stage2, DEV, problem2)

        # Display combined results
        _print_terminal_section("Final combined gm-fitting results")
        displayCombinedResults(
            best_solution_stage1,
            best_solution_stage2,
            DEV,
            problem1,
            problem2,
            LIB,
            EKVlib,
            Lmin,
            Lmax,
            Wmin,
            Wmax,
            Npts,
            model_name=model_name,
            corner_name=corner_name,
            param_tag=param_tag,
            signature_meta=signature_meta,
            tox_info=tox_info,
        )
    except Exception as exc:
        _emit_progress(progress_cb, "ciss", "fail", exc)
        raise
    _emit_progress(progress_cb, "ciss", "success", None)

    return best_solution_stage1, best_solution_stage2, id_map, traces_dict

def displayCombinedResults(best_solution_stage1, best_solution_stage2, DEV, problem1, problem2,
                          LIB, EKVlib, Lmin, Lmax, Wmin, Wmax, Npts,
                          model_name=None, corner_name=None, param_tag=None, signature_meta=None,
                          tox_info=None):
    """Display combined results from both stages and calculate u_0

    Parameters:
    -----------
    best_solution_stage1 : array - Stage 1 solution
    best_solution_stage2 : array - Stage 2 solution [CGSO]
    DEV : str - Device type
    problem1 : Problem - Stage 1 problem instance
    problem2 : Problem - Stage 2 problem instance
    LIB : str - BSIM library path
    EKVlib : str - EKV library filename
    Lmin, Lmax : float - Channel length range
    Wmin, Wmax : float - Channel width range
    Npts : int - Number of VGS sweep points
    """
    DEV = _normalize_polarity(DEV)
    model_name = model_name or DEV
    corner_name = corner_name or "TT"
    param_tag = param_tag or DEV

    # Extract Stage 1 parameters
    Theta_best = best_solution_stage1[0]
    u_0_best = best_solution_stage1[1]
    E_CRIT_best = best_solution_stage1[2]
    N_s_best = best_solution_stage1[3]
    Vth_best = best_solution_stage1[4]
    beta_best = best_solution_stage1[5] if problem1.has_beta else None

    # Extract Stage 2 parameters
    CGSO_best, = best_solution_stage2
    tox_value = _tox_value_from_info(tox_info or getattr(problem1, "tox_info", {}))
    C_OX_best = _cox_from_tox_value(tox_value)
    I_0_best = _i0_from_u0_ns_cox(u_0_best, N_s_best, C_OX_best)

    _print_terminal_section("All fitted parameters")
    _print_terminal_item("Theta", f"{Theta_best:.6e}")
    _print_terminal_item("u_0", f"{u_0_best:.6e}")
    _print_terminal_item("I_0", f"{I_0_best:.6e} (derived from u_0, N_s, C_OX)")
    _print_terminal_item("E_CRIT", f"{E_CRIT_best:.6e}")
    _print_terminal_item("N_s", f"{N_s_best:.6f}")
    _print_terminal_item("Vth", f"{Vth_best:.6e}")

    if problem1.has_beta:
        _print_terminal_item("beta", f"{beta_best:.6e}")

    _print_terminal_item("TOX", f"{tox_value:.6e} (derived from BSIM)")
    _print_terminal_item("C_OX", f"{C_OX_best:.6e} (derived from TOX)")
    _print_terminal_item("CGSO", f"{CGSO_best:.6e}")
    gm_params = {
        "Theta": float(Theta_best),
        "I_0": float(I_0_best),
        "E_CRIT": float(E_CRIT_best),
        "N_s": float(N_s_best),
        "Vth": float(Vth_best),
        "TOX": float(tox_value),
        "C_OX": float(C_OX_best),
        "CGSO": float(CGSO_best),
        "u_0": float(u_0_best),
    }
    if problem1.has_beta:
        gm_params["beta"] = float(beta_best)

    combined_file = _upsert_combined_fit_file(
        param_tag=param_tag,
        gm_params=gm_params,
        gm_signature_meta=signature_meta,
        source_lib=LIB,
    )
    print(f"\n[OK] GM parameters saved to {format_display_path(combined_file)}")

def noisefitting(DEV='nch', LIB=None, EKVlib=DEFAULT_TEMPLATE_EKV_LIB,
                 Lmin=FITTING_CFG["noise"]["Lmin"], Lmax=FITTING_CFG["noise"]["Lmax"],
                 Wmin=FITTING_CFG["noise"]["Wmin"], Wmax=FITTING_CFG["noise"]["Wmax"],
                 gridnumL=FITTING_CONTROLS["grid_num"], gridnumW=FITTING_CONTROLS["grid_num"],
                 Npts_ID=FITTING_CFG["noise"]["Npts_ID"], fmin=FITTING_CFG["noise"]["fmin"],
                 traces_dict=None,
                 noise_n_gen=FITTING_CONTROLS["noise_n_gen"], model_name=None, corner_name=None,
                 param_tag=None, signature_meta=None, progress_cb=None):
    """Noise fitting using direct thermal baseline + flicker residual optimization.
    Only uses devices where W > k*L (k from ini `wl_ratio_min`).

    Parameters:
    -----------
    DEV : str - Device type ('nch' or 'pch')
    LIB : str - BSIM library path
    EKVlib : str - EKV library filename
    Lmin, Lmax : float - Min/max channel length (m)
    Wmin, Wmax : float - Min/max channel width (m)
    gridnumL, gridnumW : int - Number of grid points
    Npts_ID : int - Number of bias points per device
    fmin : float - Minimum frequency for noise extraction (Hz)
    traces_dict : dict - Optional traces source from gmfitting

    Returns:
    --------
    flicker_results : dict - Flicker noise fitting results
    """

    DEV = _normalize_polarity(DEV)
    model_name = model_name or DEV
    corner_name = corner_name or "TT"
    param_tag = param_tag or DEV

    _ensure_noise_dirs()
    _set_binkley_workdir()
    if _ngspice_exe is None:
        raise FileNotFoundError("ngspice executable not found. Set NGSPICE_EXE or add ngspice to PATH.")
    LIB = _require_explicit_bsim_lib_stmt(LIB, "noisefitting")
    LIB = _as_spice_lib_stmt(LIB)

    _, _, fitting_range = _geometry_grid_from_fitting_range(
        Lmin, Lmax, Wmin, Wmax, gridnumL, gridnumW
    )

    # Load previous fitted parameters
    _print_terminal_section("Loading previous EKV parameters")
    combo_output_dir = _combo_log_dir(param_tag, LIB)
    ekv_params = load_ekv_parameters(param_tag, source_lib=LIB)

    I_0 = ekv_params['I_0']
    N_s = ekv_params['N_s']
    E_CRIT = ekv_params['E_CRIT']
    Theta = ekv_params['Theta']
    Vth = ekv_params['Vth']
    C_OX = ekv_params['C_OX']
    CGSO = ekv_params['CGSO']

    _print_terminal_item("Loaded I_0", f"{I_0:.6e}")
    _print_terminal_item("Loaded N_s", f"{N_s:.6f}")
    _print_terminal_item("Loaded C_OX", f"{C_OX:.6e}")
    _print_terminal_section("Extracting template-driven noise expressions")
    noise_exprs = _build_template_noise_model(DEV=DEV, EKVlib=EKVlib, ekv_params=ekv_params)
    _print_terminal_item("Flicker expression source", noise_exprs["sv_flicker"])
    _print_terminal_item("Thermal expression source", noise_exprs["sv_thermal"])

    if traces_dict is None:
        _print_terminal_section("Loading traces cache from previous gmfitting")
        traces_dict = _load_traces_cache(param_tag, source_lib=LIB)

    trace_WL = _trace_wl_pairs(traces_dict)

    # Filter: only W > k*L (synchronized with gmfitting geometry rule).
    # Noise extraction must use the exact geometry keys sampled by gmfitting;
    # regenerating a second grid can drift at floating-point boundaries and
    # break exact trace-cache lookup.
    wl_ratio_min = float(FITTING_CFG["noise"].get("wl_ratio_min", 1.0))
    valid_WL = _filter_valid_wl_by_ratio(
        trace_WL,
        strict_gt=True,
        wl_ratio_min=wl_ratio_min,
    )
    valid_WL = _filter_valid_wl_by_fitting_range(valid_WL, fitting_range)
    _print_terminal_section("Noise device selection")
    _print_terminal_item("Auto range", _format_wl_range(Lmin, Lmax, Wmin, Wmax))
    _print_terminal_item(
        "Fitting range",
        _format_wl_range(
            fitting_range["effective"]["Lmin"],
            fitting_range["effective"]["Lmax"],
            fitting_range["effective"]["Wmin"],
            fitting_range["effective"]["Wmax"],
        ),
    )
    _print_terminal_item("Trace-cache combinations", len(trace_WL))
    _print_terminal_item(f"Valid (W>{wl_ratio_min:g}*L)", len(valid_WL))
    if not valid_WL:
        pref = fitting_range.get("effective")
        raise ValueError(
            f"No valid trace-cache geometry pairs satisfy W > {wl_ratio_min:g}*L for noisefitting. "
            f"Auto {_format_wl_range(Lmin, Lmax, Wmin, Wmax)}; "
            f"Fitting range {_format_wl_range(pref['Lmin'], pref['Lmax'], pref['Wmin'], pref['Wmax'])}."
        )
    effective_range = _effective_range_from_pairs(valid_WL)
    if effective_range is not None:
        _print_terminal_item(
            "Effective range",
            _format_wl_range(
                effective_range["Lmin"],
                effective_range["Lmax"],
                effective_range["Wmin"],
                effective_range["Wmax"],
            ),
        )

    # Extract noise data
    _print_terminal_section("Extracting noise data")
    noise_data = extract_noise_data(
        valid_WL=valid_WL,
        LIB=LIB,
        DEV=DEV,
        Npts_ID=Npts_ID,
        fmin=fmin,
        traces_dict=traces_dict,
        model_name=model_name,
        use_direct_vgs=True,
    )
    _print_terminal_item("Bias points collected", len(noise_data))

    # Segmented thermal path: fit NoC only from detected BSIM white-noise tails.
    _emit_progress(progress_cb, "thermal", "start", None)
    _emit_progress(progress_cb, "thermal", "success", None)

    # Flicker noise over detected fmin~fc/10 windows.
    _emit_progress(progress_cb, "flicker", "start", None)
    try:
        flicker_results = fit_flicker_noise(
            noise_data,
            ekv_params,
            noise_exprs,
            DEV,
            LIB,
            EKVlib,
            Lmin,
            Lmax,
            Wmin,
            Wmax,
            Npts_ID,
            noise_n_gen=noise_n_gen,
            model_name=model_name,
            corner_name=corner_name,
            param_tag=param_tag,
            signature_meta=signature_meta,
        )

        # Visualization and RMS error analysis
        _print_terminal_section("Outputs")
        plot_noise_fitting(noise_data, flicker_results, ekv_params, param_tag, combo_output_dir)
        _, rms_report_lines = calculate_segmented_rms_errors(
            flicker_results,
            ekv_params,
            param_tag,
            combo_output_dir,
            signature_meta=signature_meta,
            report_file=None,
            return_report=True,
        )
        combo_file = _upsert_combined_fit_file(
            param_tag=param_tag,
            rms_lines=rms_report_lines,
            source_lib=LIB,
        )
        print(f"[OK] RMS report integrated into {format_display_path(combo_file)}")
    except Exception as exc:
        _emit_progress(progress_cb, "flicker", "fail", exc)
        raise
    _emit_progress(progress_cb, "flicker", "success", None)

    _print_terminal_section("Noise fitting complete")
    return flicker_results

def _load_kv_file(file_path):
    params = {}
    with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            if "=" not in line or line.startswith("#"):
                continue
            clean = line.split("#", 1)[0].strip()
            if "=" not in clean:
                continue
            key, value = clean.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key:
                continue
            try:
                params[key] = float(value)
            except ValueError:
                continue
    return params


def _trace_cache_file(param_tag, source_lib=None):
    return _combo_log_dir(param_tag, source_lib) / f"traces_{param_tag}.npz"


def _save_traces_cache(param_tag, traces_dict, source_lib=None):
    path = _trace_cache_file(param_tag, source_lib)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {}
    for w_val, l_dict in (traces_dict or {}).items():
        for l_val, trace in (l_dict or {}).items():
            key_prefix = f"{float(w_val):.18e}__{float(l_val):.18e}"
            for item_key in ("id", "gm", "gb", "ft", "go", "vgs", "gmId", "ciss"):
                payload_key = f"{key_prefix}__{item_key}"
                payload[payload_key] = np.array(trace.get(item_key, []), dtype=float)
    np.savez_compressed(path, **payload)
    return path


def _load_traces_cache(param_tag, source_lib=None):
    path = _trace_cache_file(param_tag, source_lib)
    if not path.exists():
        raise FileNotFoundError(f"Missing traces cache file: {format_display_path(path)}")
    traces_dict = {}
    with np.load(path, allow_pickle=False) as data:
        for payload_key in data.files:
            parts = payload_key.split("__", 2)
            if len(parts) != 3:
                continue
            w_text, l_text, item_key = parts
            try:
                w_val = float(w_text)
                l_val = float(l_text)
            except Exception:
                continue
            traces_dict.setdefault(w_val, {})
            traces_dict[w_val].setdefault(l_val, {})
            traces_dict[w_val][l_val][item_key] = np.array(data[payload_key], dtype=float)
    return traces_dict


_COMBO_GM_BEGIN = "# [GM_BEGIN]"
_COMBO_GM_END = "# [GM_END]"
_COMBO_NOISE_BEGIN = "# [NOISE_BEGIN]"
_COMBO_NOISE_END = "# [NOISE_END]"
_COMBO_RMS_BEGIN = "# [RMS_BEGIN]"
_COMBO_RMS_END = "# [RMS_END]"


def _existing_combined_fit_file(path):
    path = Path(path)
    return path


def _parse_kv_lines(lines):
    params = {}
    for line in lines:
        stripped = str(line).strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            if len(cells) >= 2:
                key = cells[0]
                value = cells[1]
                if (
                    key
                    and value
                    and not set(key) <= {"-"}
                    and key.lower() not in {"parameter", "metric", "item", "field"}
                    and not set(value) <= {"-"}
                ):
                    try:
                        params[key] = float(value)
                    except Exception:
                        pass
            continue
        clean = stripped.split("#", 1)[0].strip()
        if "=" not in clean:
            continue
        key, value = clean.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        try:
            params[key] = float(value)
        except Exception:
            continue
    return params


def _read_combined_fit_state(path):
    state = {
        "gm_params": {},
        "noise_params": {},
        "rms_lines": [],
        "gm_signature": None,
        "noise_signature": None,
    }
    path = _existing_combined_fit_file(path)
    if not path.exists():
        return state

    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    # Parse stage signatures from header comments.
    hash_map = {}
    payload_map = {}
    for line in lines:
        body = signature_comment_body(line)
        if body is None:
            continue
        m_hash = re.match(r"^SignatureHash\[(gm|noise)\]\s*=\s*(.+)$", body, flags=re.IGNORECASE)
        if m_hash:
            hash_map[str(m_hash.group(1)).lower()] = str(m_hash.group(2)).strip()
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
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                payload_map[stage] = parsed

    for stage_name in ("gm", "noise"):
        sig_hash = hash_map.get(stage_name)
        payload = payload_map.get(stage_name)
        if payload is None and not sig_hash:
            continue
        if payload is not None and not sig_hash:
            import hashlib as _hashlib
            canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
            sig_hash = _hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        state[f"{stage_name}_signature"] = {"hash": sig_hash, "payload": payload}

    # Parse sectioned parameters.
    gm_lines = []
    noise_lines = []
    rms_lines = []
    active = None
    def _section_marker(line):
        stripped = str(line).strip()
        if stripped.startswith("<!--") and stripped.endswith("-->"):
            stripped = stripped[4:-3].strip()
        if stripped.startswith("#"):
            stripped = stripped[1:].strip()
        return stripped

    for line in lines:
        marker = _section_marker(line)
        if marker == "[GM_BEGIN]":
            active = "gm"
            continue
        if marker == "[GM_END]":
            active = None
            continue
        if marker == "[NOISE_BEGIN]":
            active = "noise"
            continue
        if marker == "[NOISE_END]":
            active = None
            continue
        if marker == "[RMS_BEGIN]":
            active = "rms"
            continue
        if marker == "[RMS_END]":
            active = None
            continue
        if active == "gm":
            gm_lines.append(line)
        elif active == "noise":
            noise_lines.append(line)
        elif active == "rms":
            rms_lines.append(line)

    state["gm_params"] = _parse_kv_lines(gm_lines)
    state["noise_params"] = _parse_kv_lines(noise_lines)
    state["rms_lines"] = list(rms_lines)
    return state


def _render_param_lines(params, preferred_order):
    lines = []
    params = dict(params or {})
    lines.append("| Parameter | Value |")
    lines.append("| --- | ---: |")
    for key in preferred_order:
        if key in params:
            lines.append(f"| {key} | {_format_param_value(params.pop(key))} |")
    for key in sorted(params.keys()):
        lines.append(f"| {key} | {_format_param_value(params[key])} |")
    return lines


def _format_param_value(value):
    try:
        value = float(value)
    except Exception:
        return str(value)
    if not np.isfinite(value):
        return "nan"
    return f"{value:.3e}"


def _embedded_rms_lines(rms_lines):
    out = []
    for line in rms_lines or []:
        text = str(line)
        match = re.match(r"^(#{2,6})(\s+.+)$", text)
        if match:
            level = max(3, len(match.group(1)))
            out.append("#" * level + match.group(2))
        else:
            out.append(text)
    return out


def _upsert_combined_fit_file(
    param_tag,
    gm_params=None,
    noise_params=None,
    rms_lines=None,
    gm_signature_meta=None,
    noise_signature_meta=None,
    source_lib=None,
):
    path = _ekv_param_file(param_tag, source_lib)
    path.parent.mkdir(parents=True, exist_ok=True)
    state = _read_combined_fit_state(path)

    if gm_params is not None:
        state["gm_params"] = dict(gm_params)
    if noise_params is not None:
        state["noise_params"] = dict(noise_params)
    if rms_lines is not None:
        state["rms_lines"] = [str(line) for line in rms_lines]
    if gm_signature_meta is not None:
        state["gm_signature"] = gm_signature_meta
    if noise_signature_meta is not None:
        state["noise_signature"] = noise_signature_meta

    updated = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"# Fitted parameters for `{param_tag}`",
    ]
    lines.extend(stage_signature_header_lines("gm", state.get("gm_signature")))
    lines.extend(stage_signature_header_lines("noise", state.get("noise_signature")))
    lines.extend(
        [
            "",
            "## Basic information",
            "| Item | Value |",
            "| --- | --- |",
            f"| Combo | `{param_tag}` |",
            f"| Updated | {updated} |",
            f"| Source library | `{format_display_path(source_lib) if source_lib is not None else ''}` |",
            "",
            "## GM fitting information",
            "<!-- [GM_BEGIN] -->",
        ]
    )
    lines.extend(
        _render_param_lines(
            state.get("gm_params", {}),
            ["Theta", "u_0", "E_CRIT", "N_s", "Vth", "beta", "TOX", "C_OX", "I_0", "CGSO"],
        )
    )
    lines.extend(
        [
            "<!-- [GM_END] -->",
            "",
            "## Noise fitting information",
            "<!-- [NOISE_BEGIN] -->",
        ]
    )
    lines.extend(
        _render_param_lines(
            state.get("noise_params", {}),
            ["KF", "AF", "V_KF", "KF_EXP", "NoC", "residual_equiv_error"],
        )
    )
    lines.extend(
        [
            "<!-- [NOISE_END] -->",
            "",
            "<!-- [RMS_BEGIN] -->",
        ]
    )
    lines.extend(_embedded_rms_lines(state.get("rms_lines", []) or []))
    lines.extend(["<!-- [RMS_END] -->", ""])
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def load_ekv_parameters(param_tag, source_lib=None):
    path = _ekv_param_file(param_tag, source_lib)
    if not _existing_combined_fit_file(path).exists():
        raise FileNotFoundError(f"Missing fit parameter file: {format_display_path(path)}")
    params = _read_combined_fit_state(path).get("gm_params", {})
    required = ["Theta", "I_0", "E_CRIT", "N_s", "Vth", "TOX", "C_OX", "CGSO", "u_0"]
    missing = [k for k in required if k not in params]
    if missing:
        raise ValueError(f"Missing keys in {format_display_path(path)} [GM section]: {missing}")
    return params


def load_noise_parameters(param_tag, source_lib=None):
    path = _noise_param_file(param_tag, source_lib)
    if not _existing_combined_fit_file(path).exists():
        return {}
    return _read_combined_fit_state(path).get("noise_params", {})


def _lookup_trace_bucket(traces_dict, w_val, l_val):
    if not isinstance(traces_dict, dict):
        return {}
    try:
        W = float(w_val)
        L = float(l_val)
    except Exception:
        return {}
    if W in traces_dict and isinstance(traces_dict[W], dict) and L in traces_dict[W]:
        return dict(traces_dict[W][L] or {})
    return {}


def _log_downsample_id_values(id_values, n_points):
    arr = np.array(id_values, dtype=float).reshape(-1)
    arr = arr[np.isfinite(arr)]
    if arr.size == 0:
        return np.array([], dtype=float)

    order = np.argsort(np.abs(arr))
    sorted_arr = arr[order]
    n_points = max(int(n_points), 1)
    if sorted_arr.size <= n_points:
        return sorted_arr

    idx = np.geomspace(1, sorted_arr.size, num=n_points)
    idx = np.round(idx - 1).astype(int)
    idx = np.clip(idx, 0, sorted_arr.size - 1)
    idx = np.unique(np.concatenate(([0], idx, [sorted_arr.size - 1])))
    if idx.size > n_points:
        pick = np.round(np.linspace(0, idx.size - 1, n_points)).astype(int)
        idx = idx[pick]
    return sorted_arr[idx]


def _longest_true_run(mask):
    best_start = -1
    best_len = 0
    curr_start = -1
    curr_len = 0
    for idx, flag in enumerate(mask):
        if bool(flag):
            if curr_len == 0:
                curr_start = idx
            curr_len += 1
            if curr_len > best_len:
                best_len = curr_len
                best_start = curr_start
        else:
            curr_start = -1
            curr_len = 0
    if best_len <= 0:
        return -1, 0
    return int(best_start), int(best_len)


def _positive_sorted_spectrum(freq, sv_bsim):
    freq_arr = np.array(freq, dtype=float).reshape(-1)
    sv_arr = np.array(sv_bsim, dtype=float).reshape(-1)
    k = min(freq_arr.size, sv_arr.size)
    if k <= 0:
        return np.array([], dtype=float), np.array([], dtype=float)
    freq_arr = freq_arr[:k]
    sv_arr = sv_arr[:k]
    valid = np.isfinite(freq_arr) & np.isfinite(sv_arr) & (freq_arr > 0.0) & (sv_arr > 0.0)
    freq_arr = freq_arr[valid]
    sv_arr = sv_arr[valid]
    if freq_arr.size:
        order = np.argsort(freq_arr)
        freq_arr = freq_arr[order]
        sv_arr = sv_arr[order]
    return freq_arr, sv_arr


def detect_noise_thermal_tail(
    freq,
    sv_bsim,
    *,
    num_dec=10,
    r_tol=0.1,
    high_freq_tail_ratio=0.4,
):
    """Detect a flat high-frequency BSIM white-noise tail without using EKV AF."""
    diag = {
        "tail_valid": False,
        "source": "no_tail",
        "reason": "insufficient_points",
        "x_threshold": np.nan,
        "num_dec": int(max(int(num_dec), 1)),
        "r_tol": float(max(float(r_tol), 1e-8)),
        "tail_pairs": 0,
        "tail_hits": 0,
        "min_run_required": 0,
        "longest_run": 0,
        "run_start_idx": -1,
        "run_end_idx": -1,
        "tail_start_idx": -1,
        "tail_end_idx": -1,
        "fh": np.nan,
        "fh2": np.nan,
        "sv_tail_median": np.nan,
    }

    freq_arr, sv_arr = _positive_sorted_spectrum(freq, sv_bsim)
    if freq_arr.size <= 2:
        return diag

    num_dec_eff = max(int(num_dec), 1)
    r_tol_eff = max(float(r_tol), 1e-8)
    g = 10.0 ** (1.0 / float(num_dec_eff))
    x_threshold = max(float(10.0 * np.log10((1.0 + r_tol_eff) / (1.0 + r_tol_eff / g))), 0.0)
    diag["x_threshold"] = x_threshold

    y = 10.0 * np.abs(np.diff(np.log10(sv_arr)))
    n_pairs = int(y.size)
    if n_pairs <= 0:
        diag["reason"] = "insufficient_pairs"
        return diag

    tail_ratio = float(np.clip(high_freq_tail_ratio, 0.1, 1.0))
    tail_pairs = max(int(np.ceil(n_pairs * tail_ratio)), 1)
    tail_start = max(n_pairs - tail_pairs, 0)
    tail_mask = np.zeros(n_pairs, dtype=bool)
    tail_mask[tail_start:] = True

    candidate = (y <= x_threshold) & tail_mask
    run_start, run_len = _longest_true_run(candidate)
    m_required = max(3, int(np.ceil(0.3 * num_dec_eff)))

    diag["tail_pairs"] = int(tail_pairs)
    diag["tail_hits"] = int(np.sum(candidate))
    diag["min_run_required"] = int(m_required)
    diag["longest_run"] = int(run_len)
    diag["run_start_idx"] = int(run_start) if run_start >= 0 else -1
    diag["run_end_idx"] = int(run_start + run_len - 1) if run_start >= 0 else -1

    if run_len < m_required or run_start < 0:
        diag["reason"] = "tail_run_too_short"
        return diag

    point_start = int(run_start)
    point_end = int(run_start + run_len)
    sv_seg = sv_arr[point_start:point_end + 1]
    freq_seg = freq_arr[point_start:point_end + 1]
    if sv_seg.size < 2 or freq_seg.size < 2:
        diag["reason"] = "tail_window_too_short"
        return diag

    sv_tail_median = float(np.median(sv_seg))
    if not np.isfinite(sv_tail_median) or sv_tail_median <= 0.0:
        diag["reason"] = "invalid_tail_median"
        return diag

    diag.update(
        {
            "tail_valid": True,
            "source": "adaptive_tail",
            "reason": "ok",
            "tail_start_idx": point_start,
            "tail_end_idx": point_end,
            "fh": float(freq_seg[0]),
            "fh2": float(freq_seg[-1]),
            "f_hit_start": float(freq_seg[0]),
            "f_hit_end": float(freq_seg[-1]),
            "sv_tail_median": sv_tail_median,
        }
    )
    return diag


def estimate_noise_corner_frequency(freq, sv_bsim, tail_diag):
    """Infer fc from the BSIM thermal floor: first point where Sv <= 2*Sth."""
    result = {
        "fc_valid": False,
        "fc": np.nan,
        "reason": "no_tail",
    }
    if not bool(tail_diag.get("tail_valid", False)):
        return result
    sv_tail = float(tail_diag.get("sv_tail_median", np.nan))
    fh = float(tail_diag.get("fh", np.nan))
    if not np.isfinite(sv_tail) or sv_tail <= 0.0 or not np.isfinite(fh):
        result["reason"] = "invalid_tail"
        return result

    freq_arr, sv_arr = _positive_sorted_spectrum(freq, sv_bsim)
    mask = freq_arr <= fh
    freq_pre = freq_arr[mask]
    sv_pre = sv_arr[mask]
    if freq_pre.size < 2:
        result["reason"] = "insufficient_pre_tail_points"
        return result

    threshold = 2.0 * sv_tail
    crossing = np.where(sv_pre <= threshold)[0]
    if crossing.size == 0:
        result["reason"] = "no_fc_crossing"
        return result

    idx = int(crossing[0])
    result.update({"fc_valid": True, "fc": float(freq_pre[idx]), "reason": "ok"})
    return result


def _robust_upper_zscore(value, median, mad, *, eps=1e-12):
    if not np.isfinite(value) or not np.isfinite(median):
        return np.nan
    scale = float(mad) if np.isfinite(mad) and mad > eps else eps
    return max(0.0, float(value - median) / scale)


def _four_band_outlier_weight(score):
    if not np.isfinite(score):
        return 0.05
    if score <= 2.0:
        return 1.0
    if score <= 3.0:
        return 0.70
    if score <= 4.0:
        return 0.35
    return 0.05


def estimate_noise_thermal_baseline(
    freq,
    sv_bsim,
    *,
    formula_thermal=np.nan,
    num_dec=10,
    r_tol=0.1,
    high_freq_tail_ratio=0.4,
):
    """
    Estimate thermal baseline from Sv spectrum using Y/X rule without flatness check.

    Y_i = 10 * |log10(Sv_i) - log10(Sv_{i+1})|
    X   = 10 * log10((1 + r_tol) / (1 + r_tol / g)), g = 10^(1/num_dec)

    Decision:
    - Only inspect high-frequency tail adjacent pairs.
    - Find longest consecutive run where Y_i <= X.
    - If run length >= M (M=max(3, ceil(0.3*num_dec))), use median of run points.
    - Else fallback to formula_thermal (or tail-median if formula is unavailable).
    """
    diag = {
        "source": "formula",
        "x_threshold": np.nan,
        "num_dec": int(max(int(num_dec), 1)),
        "r_tol": float(max(float(r_tol), 1e-8)),
        "tail_pairs": 0,
        "tail_hits": 0,
        "min_run_required": 0,
        "longest_run": 0,
        "run_start_idx": -1,
        "run_end_idx": -1,
        "f_hit_start": np.nan,
        "f_hit_end": np.nan,
    }

    tail_diag = detect_noise_thermal_tail(
        freq,
        sv_bsim,
        num_dec=num_dec,
        r_tol=r_tol,
        high_freq_tail_ratio=high_freq_tail_ratio,
    )
    diag.update(tail_diag)
    if bool(tail_diag.get("tail_valid", False)):
        thermal_est = float(tail_diag.get("sv_tail_median", np.nan))
        if np.isfinite(thermal_est) and thermal_est > 0.0:
            diag["source"] = "adaptive_y"
            return thermal_est, diag

    freq_arr, sv_arr = _positive_sorted_spectrum(freq, sv_bsim)
    if freq_arr.size <= 2:
        fallback = float(formula_thermal) if np.isfinite(formula_thermal) and formula_thermal > 0.0 else np.nan
        if not np.isfinite(fallback) or fallback <= 0.0:
            tail = sv_arr[np.isfinite(sv_arr) & (sv_arr > 0.0)]
            fallback = float(np.median(tail)) if tail.size else np.nan
            diag["source"] = "tail_median_fallback"
        return fallback, diag

    if np.isfinite(formula_thermal) and float(formula_thermal) > 0.0:
        diag["source"] = "formula"
        return float(formula_thermal), diag

    num_dec_eff = max(int(num_dec), 1)
    tail_vals = sv_arr[-max(2, num_dec_eff):]
    tail_vals = tail_vals[np.isfinite(tail_vals) & (tail_vals > 0.0)]
    diag["source"] = "tail_median_fallback"
    if tail_vals.size:
        return float(np.median(tail_vals)), diag
    return np.nan, diag


def extract_noise_data(valid_WL, LIB, DEV, Npts_ID, fmin, traces_dict, model_name=None, use_direct_vgs=False):
    """Extract BSIM noise data using per-(W,L) points sampled from gmfitting traces."""
    # Both noise routes launch ngspice from FITTING_WORK_DIR, even for cir/ decks.
    spice_lib = _as_spice_lib_stmt(LIB, ngspice_cwd=FITTING_WORK_DIR)
    DEV = _normalize_polarity(DEV)
    model_name = model_name or DEV

    refDes = NGSPICE_OP_CFG["refdes"]
    M = NGSPICE_OP_CFG["m"]
    VDD = NGSPICE_OP_CFG["vdd"]
    VS_CFG = float(NGSPICE_OP_CFG["vs"])
    VDS_CFG = float(NGSPICE_OP_CFG["vds"])
    VBS_CFG = float(NGSPICE_OP_CFG["vbs"])
    if DEV == "pch":
        VS = VDD
        VD = VDD - VDS_CFG
        VB = VDD - VBS_CFG
    else:
        VS = VS_CFG
        VD = VS + VDS_CFG
        VB = VS + VBS_CFG

    id_min_threshold = max(float(NOISE_EXTRACTION_CFG["id_min_threshold"]), 0.0)

    noise_data = {}

    for W_v, L_v in valid_WL:

        noise_data[(W_v, L_v)] = {
            'id': [],
            'freq': [],
            'sv_inoise': [],
            'ft': [],
            'gm': [],
            'ciss': [],
            'vgs_input': [],
            'vgs_realized': [],
            'noise_path': [],
        }

        trace = _lookup_trace_bucket(traces_dict, W_v, L_v)
        id_series = np.array(trace.get("id", []), dtype=float).reshape(-1)
        gm_series = np.array(trace.get("gm", []), dtype=float).reshape(-1)
        ciss_series = np.array(trace.get("ciss", []), dtype=float).reshape(-1)
        ft_series = np.array(trace.get("ft", []), dtype=float).reshape(-1)
        vgs_series = np.array(trace.get("vgs", []), dtype=float).reshape(-1)
        vgs_input_series = _intended_vgs_series_from_trace(trace, DEV, vgs_series)
        if id_series.size == 0:
            continue

        id_series_internal = _internal_signed_quantity(id_series, DEV, "id")
        id_candidates = id_series_internal[np.isfinite(id_series_internal)]
        if id_candidates.size == 0:
            continue
        id_candidates = np.abs(id_candidates)

        if id_min_threshold > 0.0:
            id_candidates = id_candidates[np.abs(id_candidates) >= id_min_threshold]
        ID_list = _log_downsample_id_values(id_candidates, Npts_ID)

        for ID_val in ID_list:
            try:
                finite_idx = np.where(np.isfinite(id_series_internal))[0]
                if finite_idx.size == 0:
                    continue
                abs_err = np.abs(id_series_internal[finite_idx] - float(ID_val))
                best_idx = int(finite_idx[int(np.argmin(abs_err))])

                actual_id_trace = float(id_series_internal[best_idx])
                actual_id_for_spice = _spice_signed_id_from_internal(actual_id_trace, DEV)
                gm_val = float(gm_series[best_idx]) if best_idx < gm_series.size else np.nan
                cgg_val = float(ciss_series[best_idx]) if best_idx < ciss_series.size else np.nan
                ft_val = float(ft_series[best_idx]) if best_idx < ft_series.size else np.nan
                vgs_input_val = float(vgs_input_series[best_idx]) if best_idx < vgs_input_series.size else (
                    float(vgs_series[best_idx]) if best_idx < vgs_series.size else np.nan
                )
                if (not np.isfinite(ft_val)) and np.isfinite(gm_val) and np.isfinite(cgg_val) and (cgg_val != 0.0):
                    ft_val = gm_val / (2 * np.pi * cgg_val)
                if not np.isfinite(ft_val):
                    continue

                # Dynamic fmax based on ft
                fmax = ft_val / NOISE_EXTRACTION_CFG["fmax_divisor"]
                fmax = np.clip(
                    fmax,
                    NOISE_EXTRACTION_CFG["fmax_clip_min"],
                    NOISE_EXTRACTION_CFG["fmax_clip_max"],
                )
                numDec = NOISE_EXTRACTION_CFG["num_dec"]

                # Extract noise spectrum
                device2 = sl.MOS(refDes, spice_lib, model_name, W_v, L_v, M)
                _prepare_mos_op_workspace()
                with _pushd(FITTING_WORK_DIR):
                    with _slicap_mos_template_context():
                        with suppress_output():
                            if use_direct_vgs:
                                inoiseTraceDict, _, _, vgs_realized_val = _get_sv_inoise_from_vgs_with_compat(
                                    device2,
                                    vgs_input_val,
                                    VD,
                                    VS,
                                    VB,
                                    fmin,
                                    fmax,
                                    numDec,
                                )
                            else:
                                inoiseTraceDict, _, _ = _get_sv_inoise_with_compat(
                                    device2,
                                    actual_id_for_spice, VD, VS, VB, fmin, fmax, numDec
                                )

                trace = inoiseTraceDict.get('inoise')
                if trace is not None:
                    freq_data = np.array(trace.xData, dtype=float)
                    sv_data = np.array(trace.yData, dtype=float)
                    if not use_direct_vgs:
                        realized_vgs_raw = np.array(device2.params.get("v(vgs)", []), dtype=float).reshape(-1)
                        if realized_vgs_raw.size:
                            vgs_realized_val = float(_internal_signed_quantity(realized_vgs_raw[:1], DEV, "vgs")[0])
                        else:
                            vgs_realized_val = np.nan

                    noise_data[(W_v, L_v)]['id'].append(actual_id_trace)
                    noise_data[(W_v, L_v)]['freq'].append(freq_data)
                    noise_data[(W_v, L_v)]['sv_inoise'].append(sv_data)
                    noise_data[(W_v, L_v)]['ft'].append(ft_val)
                    noise_data[(W_v, L_v)]['gm'].append(gm_val)
                    noise_data[(W_v, L_v)]['ciss'].append(cgg_val)
                    noise_data[(W_v, L_v)]['vgs_input'].append(vgs_input_val)
                    noise_data[(W_v, L_v)]['vgs_realized'].append(vgs_realized_val)
                    noise_data[(W_v, L_v)]['noise_path'].append("direct_vgs" if use_direct_vgs else "legacy_id")

            except Exception as e:
                continue

    return noise_data


def diagnose_getsv_inoise_calls(valid_WL, LIB, DEV, Npts_ID, fmin, traces_dict, model_name=None):
    """
    Lightweight diagnostic probe for getSv_inoise behavior.
    Returns attempt/success counters and representative rows for markdown reports.
    """
    DEV = _normalize_polarity(DEV)
    model_name = model_name or DEV

    spice_lib = _as_spice_lib_stmt(LIB, ngspice_cwd=FITTING_WORK_DIR)
    refDes = NGSPICE_OP_CFG["refdes"]
    M = NGSPICE_OP_CFG["m"]
    VDD = NGSPICE_OP_CFG["vdd"]
    VS_CFG = float(NGSPICE_OP_CFG["vs"])
    VDS_CFG = float(NGSPICE_OP_CFG["vds"])
    VBS_CFG = float(NGSPICE_OP_CFG["vbs"])
    if DEV == "pch":
        VS = VDD
        VD = VDD - VDS_CFG
        VB = VDD - VBS_CFG
    else:
        VS = VS_CFG
        VD = VS + VDS_CFG
        VB = VS + VBS_CFG

    id_min_threshold = max(float(NOISE_EXTRACTION_CFG["id_min_threshold"]), 0.0)

    report = {
        "status": "empty",
        "attempts": 0,
        "success": 0,
        "inoise_missing": 0,
        "id_candidates": 0,
        "id_samples": 0,
        "compat_swallowed_missing_csv": 0,
        "exception_counts": {},
        "rows": [],
    }

    for W_v, L_v in valid_WL:
        trace = _lookup_trace_bucket(traces_dict, W_v, L_v)
        id_series = np.array(trace.get("id", []), dtype=float).reshape(-1)
        gm_series = np.array(trace.get("gm", []), dtype=float).reshape(-1)
        ciss_series = np.array(trace.get("ciss", []), dtype=float).reshape(-1)
        ft_series = np.array(trace.get("ft", []), dtype=float).reshape(-1)
        if id_series.size == 0:
            continue

        id_series_internal = _internal_signed_quantity(id_series, DEV, "id")
        id_candidates = id_series_internal[np.isfinite(id_series_internal)]
        if id_candidates.size == 0:
            continue
        id_candidates = np.abs(id_candidates)

        if id_min_threshold > 0.0:
            id_candidates = id_candidates[np.abs(id_candidates) >= id_min_threshold]
        ID_list = _log_downsample_id_values(id_candidates, Npts_ID)

        report["id_candidates"] += int(id_candidates.size)
        report["id_samples"] += int(ID_list.size)

        for ID_val in ID_list:
            report["attempts"] += 1
            try:
                finite_idx = np.where(np.isfinite(id_series_internal))[0]
                if finite_idx.size == 0:
                    continue
                abs_err = np.abs(id_series_internal[finite_idx] - float(ID_val))
                best_idx = int(finite_idx[int(np.argmin(abs_err))])

                actual_id_trace = float(id_series_internal[best_idx])
                actual_id_for_spice = _spice_signed_id_from_internal(actual_id_trace, DEV)
                gm_val = float(gm_series[best_idx]) if best_idx < gm_series.size else np.nan
                cgg_val = float(ciss_series[best_idx]) if best_idx < ciss_series.size else np.nan
                ft_val = float(ft_series[best_idx]) if best_idx < ft_series.size else np.nan
                if (not np.isfinite(ft_val)) and np.isfinite(gm_val) and np.isfinite(cgg_val) and (cgg_val != 0.0):
                    ft_val = gm_val / (2 * np.pi * cgg_val)
                if not np.isfinite(ft_val):
                    continue

                fmax = ft_val / NOISE_EXTRACTION_CFG["fmax_divisor"]
                fmax = np.clip(
                    fmax,
                    NOISE_EXTRACTION_CFG["fmax_clip_min"],
                    NOISE_EXTRACTION_CFG["fmax_clip_max"],
                )
                numDec = NOISE_EXTRACTION_CFG["num_dec"]

                device2 = sl.MOS(refDes, spice_lib, model_name, W_v, L_v, M)
                compat_diag = {}
                _prepare_mos_op_workspace()
                with _pushd(FITTING_WORK_DIR):
                    with _slicap_mos_template_context():
                        with suppress_output():
                            inoiseTraceDict, _, _ = _get_sv_inoise_with_compat(
                                device2,
                                actual_id_for_spice,
                                VD,
                                VS,
                                VB,
                                fmin,
                                fmax,
                                numDec,
                                compat_diag=compat_diag,
                            )
                report["compat_swallowed_missing_csv"] += int(
                    compat_diag.get("mos_noise_csv_missing", 0)
                )

                trace_data = inoiseTraceDict.get("inoise")
                if trace_data is None:
                    report["inoise_missing"] += 1
                    continue

                freq_data = np.array(trace_data.xData, dtype=float).reshape(-1)
                sv_data = np.array(trace_data.yData, dtype=float).reshape(-1)
                k = min(freq_data.size, sv_data.size)
                if k <= 0:
                    report["inoise_missing"] += 1
                    continue
                freq_data = freq_data[:k]
                sv_data = sv_data[:k]
                report["success"] += 1
                report["rows"].append(
                    {
                        "id_target": float(ID_val),
                        "id_used": float(actual_id_for_spice),
                        "id_trace": float(actual_id_trace),
                        "freq_len": int(k),
                        "fmin": float(np.nanmin(freq_data)),
                        "fmax": float(np.nanmax(freq_data)),
                        "sv_pos_ratio": float(np.mean(sv_data > 0.0)),
                    }
                )
            except Exception as exc:
                key = f"{type(exc).__name__}: {str(exc)}"
                report["exception_counts"][key] = int(report["exception_counts"].get(key, 0)) + 1

    if report["success"] > 0:
        report["status"] = "ok"
    elif report["attempts"] > 0:
        report["status"] = "error"
    else:
        report["status"] = "empty"
    return report

def fit_flicker_noise(noise_data, ekv_params, noise_exprs, DEV,
                     LIB, EKVlib, Lmin, Lmax, Wmin, Wmax, Npts_ID,
                     noise_n_gen=FITTING_CONTROLS["noise_n_gen"],
                     model_name=None, corner_name=None, param_tag=None, signature_meta=None,
                     persist_noise_params=True):
    """Fit flicker noise from residual using the noisyNullor-equivalent formula.
    Model aligned with the generated noisyNullor subckt:
        Sv_flicker = chi * K_F / (C_OX * c_iss * f^AF)
    All EKV-side expressions must come from the template noisyNullor subckt.

    Parameters:
    -----------
    noise_data : dict - Noise data from BSIM
    ekv_params : dict - Previously fitted EKV parameters
    noise_exprs : dict - Noise-related expressions
    DEV : str - Device type
    LIB : str - BSIM library path
    EKVlib : str - EKV library filename
    Lmin, Lmax : float - Channel length range
    Wmin, Wmax : float - Channel width range
    Npts_ID : int - ID points used for each (W, L) noise sample
    """

    required_eval_keys = (
        "eval_gamma",
        "eval_ic",
        "eval_gm",
        "eval_ciss",
        "eval_chi",
        "eval_thermal",
        "eval_flicker",
    )
    missing_eval_keys = [key for key in required_eval_keys if not callable(noise_exprs.get(key))]
    if missing_eval_keys:
        raise ValueError(
            "Noise fitting requires template-driven noisyNullor evaluators. "
            f"Missing: {missing_eval_keys}"
        )

    Gamma_func = noise_exprs["eval_gamma"]
    IC_func = noise_exprs["eval_ic"]
    g_m_func = noise_exprs["eval_gm"]
    c_iss_func = noise_exprs["eval_ciss"]
    chi_func = noise_exprs["eval_chi"]
    thermal_func = noise_exprs["eval_thermal"]
    flicker_func = noise_exprs["eval_flicker"]

    # Build segmented noise fitting records from Direct-VGS BSIM spectra.
    residual_data = []
    baseline_source_stats = {}
    baseline_diag_samples = []
    noc_log_ratios = []

    min_flicker_points = max(int(NOISE_EXTRACTION_CFG["flicker_window_min_points"]), 1)
    min_flicker_decades = max(float(NOISE_EXTRACTION_CFG["flicker_window_min_decades"]), 0.0)

    for (W, L), data in noise_data.items():
        for i, ID_val in enumerate(data['id']):
            freq = np.array(data['freq'][i], dtype=float)
            sv_bsim = np.array(data['sv_inoise'][i], dtype=float)
            ft_val = data['ft'][i]
            vgs_input = data.get("vgs_input", [np.nan] * len(data["id"]))[i]
            vgs_realized = data.get("vgs_realized", [np.nan] * len(data["id"]))[i]

            try:
                gamma = float(np.asarray(Gamma_func(ID_val, W, L), dtype=float))
                IC = float(np.asarray(IC_func(ID_val, W, L), dtype=float))
                gm_lib = float(np.asarray(g_m_func(ID_val, W, L), dtype=float))
                c_iss_ekv = float(np.asarray(c_iss_func(ID_val, W, L), dtype=float))
                chi_ekv = float(np.asarray(chi_func(ID_val, W, L), dtype=float))
                formula_thermal = float(np.asarray(thermal_func(ID_val, W, L, 1.0), dtype=float))
            except Exception:
                gamma = np.nan
                IC = np.nan
                gm_lib = np.nan
                c_iss_ekv = np.nan
                chi_ekv = np.nan
                formula_thermal = np.nan

            # Thermal noise from template noisyNullor. In the segmented path,
            # this is a fitted baseline candidate, not a fallback.
            tail_diag = detect_noise_thermal_tail(
                freq=freq,
                sv_bsim=sv_bsim,
                num_dec=NOISE_EXTRACTION_CFG["num_dec"],
                r_tol=NOISE_EXTRACTION_CFG["flicker_thermal_tol"],
            )
            fc_diag = estimate_noise_corner_frequency(freq, sv_bsim, tail_diag)
            freq_pos, sv_pos = _positive_sorted_spectrum(freq, sv_bsim)

            thermal_status = "ok" if bool(tail_diag.get("tail_valid", False)) else "skip:no_tail"
            flicker_status = thermal_status
            fc = float(fc_diag.get("fc", np.nan))
            flicker_f_low = float(freq_pos[0]) if freq_pos.size else np.nan
            flicker_f_high = fc / 10.0 if np.isfinite(fc) else np.nan
            flicker_mask = np.zeros(freq_pos.size, dtype=bool)
            flicker_points = 0
            flicker_decades = 0.0
            if thermal_status == "ok":
                if not bool(fc_diag.get("fc_valid", False)):
                    flicker_status = "skip:no_fc"
                else:
                    flicker_mask = (
                        np.isfinite(freq_pos)
                        & (freq_pos >= flicker_f_low)
                        & (freq_pos <= flicker_f_high)
                    )
                    flicker_points = int(np.sum(flicker_mask))
                    if np.isfinite(flicker_f_low) and np.isfinite(flicker_f_high) and flicker_f_high > flicker_f_low:
                        flicker_decades = float(np.log10(flicker_f_high / flicker_f_low))
                    if flicker_points < min_flicker_points or flicker_decades < min_flicker_decades:
                        flicker_status = "skip:window_short"
                    else:
                        flicker_status = "ok"

            thermal_mask = np.zeros(freq_pos.size, dtype=bool)
            if thermal_status == "ok":
                fh = float(tail_diag.get("fh", np.nan))
                fh2 = float(tail_diag.get("fh2", np.nan))
                thermal_mask = (
                    np.isfinite(freq_pos)
                    & (freq_pos >= fh)
                    & (freq_pos <= fh2)
                )
                if np.sum(thermal_mask) < 2:
                    thermal_status = "skip:window_short"

            if thermal_status == "ok" and np.isfinite(formula_thermal) and formula_thermal > 0.0:
                tail_vals = sv_pos[thermal_mask]
                tail_vals = tail_vals[np.isfinite(tail_vals) & (tail_vals > 0.0)]
                if tail_vals.size:
                    noc_log_ratios.extend(np.log10(tail_vals / formula_thermal).tolist())

            source = str(tail_diag.get("source", "unknown"))
            if len(baseline_diag_samples) < 5:
                baseline_diag_samples.append(
                    {
                        "W": float(W),
                        "L": float(L),
                        "ID": float(ID_val),
                        "source": source,
                        "X": float(tail_diag.get("x_threshold", np.nan)),
                        "run": int(tail_diag.get("longest_run", 0)),
                        "run_req": int(tail_diag.get("min_run_required", 0)),
                        "f_start": float(tail_diag.get("fh", np.nan)),
                        "f_end": float(tail_diag.get("fh2", np.nan)),
                    }
                )
            baseline_source_stats[source] = int(baseline_source_stats.get(source, 0)) + 1

            residual_data.append({
                'W': W,
                'L': L,
                'ID': ID_val,
                'IC': IC,
                'ft': ft_val,
                'freq': freq_pos,
                'sv_bsim': sv_pos,
                'c_iss_ekv': c_iss_ekv,
                'chi_ekv': chi_ekv,
                'thermal_base': formula_thermal,
                'baseline_source': source,
                'tail_diag': tail_diag,
                'fc_diag': fc_diag,
                'fc': fc,
                'fh': float(tail_diag.get("fh", np.nan)),
                'fh2': float(tail_diag.get("fh2", np.nan)),
                'flicker_f_low': flicker_f_low,
                'flicker_f_high': flicker_f_high,
                'flicker_points': flicker_points,
                'flicker_decades': flicker_decades,
                'thermal_mask': thermal_mask,
                'flicker_mask': flicker_mask,
                'thermal_status': thermal_status,
                'flicker_status': flicker_status,
                'vgs_input': vgs_input,
                'vgs_realized': vgs_realized,
            })

    _print_terminal_section("Thermal fitting")
    total_baseline_samples = int(sum(baseline_source_stats.values()))
    if total_baseline_samples > 0:
        _print_terminal_subsection("Thermal baseline source stats")
        for key in sorted(baseline_source_stats.keys()):
            count = int(baseline_source_stats[key])
            ratio = 100.0 * float(count) / float(total_baseline_samples)
            _print_terminal_item(key, f"{count}/{total_baseline_samples} ({ratio:.1f}%)")
        if baseline_diag_samples:
            _print_terminal_subsection("Thermal baseline preview (first <=5 samples)")
            for item in baseline_diag_samples:
                print(
                    "  - "
                    f"W={item['W']:.3e}, L={item['L']:.3e}, ID={item['ID']:.3e}, "
                    f"src={item['source']}, X={item['X']:.3e}, "
                    f"run={item['run']}/{item['run_req']}, "
                    f"f=[{item['f_start']:.3e}, {item['f_end']:.3e}]"
                )

    noc_default = float(NOISE_EXTRACTION_CFG["thermal_noc_default"])
    noc_min = float(NOISE_EXTRACTION_CFG["thermal_noc_min"])
    noc_max = float(NOISE_EXTRACTION_CFG["thermal_noc_max"])
    if noc_min > noc_max:
        noc_min, noc_max = noc_max, noc_min
    if bool(NOISE_EXTRACTION_CFG["thermal_noc_enable"]) and noc_log_ratios:
        noc_best = float(10.0 ** np.mean(np.array(noc_log_ratios, dtype=float)))
        noc_best = float(np.clip(noc_best, noc_min, noc_max))
    else:
        noc_best = float(np.clip(noc_default, noc_min, noc_max))

    thermal_valid_count = sum(1 for rd in residual_data if rd.get("thermal_status") == "ok")
    flicker_valid_count = sum(1 for rd in residual_data if rd.get("flicker_status") == "ok")
    _print_terminal_subsection("Thermal fitting summary")
    _print_terminal_item("thermal-valid points", f"{thermal_valid_count}/{len(residual_data)}")
    _print_terminal_item("fitted NoC", f"{noc_best:.6f}")

    if flicker_valid_count <= 0:
        raise ValueError(
            "No valid segmented flicker fitting points found. "
            "Check thermal tail detection and flicker_window_min_* settings."
        )

    fixed_noc = float(noc_best)

    def _evaluate_candidate(params):
        KF_base = float(params["KF"])
        AF = float(params["AF"])
        V_KF = float(params["V_KF"])
        KF_EXP = float(params.get("KF_EXP", 2.0))
        NoC = float(fixed_noc)

        min_residual_points = max(3, int(NOISE_EXTRACTION_CFG.get("residual_valid_min_points", 3)))
        min_residual_ratio = float(NOISE_EXTRACTION_CFG.get("residual_valid_min_ratio", 0.7))

        flicker_errors = []
        thermal_errors = []
        log_rmses = []
        slope_rmses = []
        point_rows = []

        for idx, rd in enumerate(residual_data):
            freq = np.asarray(rd.get("freq", []), dtype=float)
            sv_bsim = np.asarray(rd.get("sv_bsim", []), dtype=float)
            ID_val = float(rd.get("ID", np.nan))
            W = float(rd.get("W", np.nan))
            L = float(rd.get("L", np.nan))
            thermal_base = float(rd.get("thermal_base", np.nan))
            if freq.size == 0 or sv_bsim.size == 0 or not np.isfinite(thermal_base) or thermal_base <= 0.0:
                continue

            try:
                sv_flicker = np.asarray(
                    flicker_func(ID_val, W, L, freq, KF_base, AF, V_KF, KF_EXP),
                    dtype=float,
                )
            except Exception:
                continue
            if sv_flicker.shape != freq.shape:
                continue
            try:
                sv_thermal = float(np.asarray(thermal_func(ID_val, W, L, NoC), dtype=float))
            except Exception:
                continue
            if not np.isfinite(sv_thermal) or sv_thermal <= 0.0:
                continue
            sv_total = sv_thermal + sv_flicker

            row_info = {
                "index": int(idx),
                "W": float(W),
                "L": float(L),
                "flicker_error": np.nan,
                "thermal_error": np.nan,
                "residual_log_rmse": np.nan,
                "slope_rmse": np.nan,
                "slope_var": np.nan,
                "residual_status": "skip:unscored",
                "weight": 1.0,
                "outlier_score": 0.0,
            }

            for segment in ("flicker", "thermal"):
                mask = np.asarray(rd.get(f"{segment}_mask", []), dtype=bool)
                status = str(rd.get(f"{segment}_status", "skip:unknown"))
                if status != "ok" or mask.size != freq.size or int(np.sum(mask)) < 2:
                    continue
                freq_seg = freq[mask]
                bsim_seg = sv_bsim[mask]
                ekv_seg = sv_total[mask]
                valid = (
                    np.isfinite(freq_seg)
                    & np.isfinite(bsim_seg)
                    & np.isfinite(ekv_seg)
                    & (bsim_seg >= 0.0)
                    & (ekv_seg >= 0.0)
                )
                if int(np.sum(valid)) < 2:
                    continue
                bsim_integral = float(np.trapezoid(bsim_seg[valid], freq_seg[valid]))
                ekv_integral = float(np.trapezoid(ekv_seg[valid], freq_seg[valid]))
                if (
                    not np.isfinite(bsim_integral)
                    or not np.isfinite(ekv_integral)
                    or bsim_integral <= 0.0
                    or ekv_integral < 0.0
                ):
                    continue
                vrms_bsim = float(np.sqrt(bsim_integral))
                vrms_ekv = float(np.sqrt(ekv_integral))
                error_pct = float(abs(vrms_ekv - vrms_bsim) / vrms_bsim * 100.0)
                if not np.isfinite(error_pct):
                    continue
                if segment == "flicker":
                    row_info["flicker_error"] = error_pct
                else:
                    row_info["thermal_error"] = error_pct

            flicker_mask = np.asarray(rd.get("flicker_mask", []), dtype=bool)
            if str(rd.get("flicker_status", "skip:unknown")) != "ok" or flicker_mask.size != freq.size or int(np.sum(flicker_mask)) < 3:
                row_info["residual_status"] = str(rd.get("flicker_status", "skip:unknown"))
                point_rows.append(row_info)
                continue
            freq_seg = freq[flicker_mask]
            resid_target = sv_bsim[flicker_mask] - sv_thermal
            pred_seg = sv_flicker[flicker_mask]
            base_valid = (
                np.isfinite(freq_seg)
                & np.isfinite(resid_target)
                & np.isfinite(pred_seg)
                & (freq_seg > 0.0)
            )
            if int(np.sum(base_valid)) < 3:
                row_info["residual_status"] = "skip:invalid_residual"
                row_info["weight"] = 0.0
                point_rows.append(row_info)
                continue
            positive_mask = base_valid & (resid_target > 0.0) & (pred_seg > 0.0)
            positive_points = int(np.sum(positive_mask))
            positive_ratio = float(positive_points) / float(np.sum(base_valid)) if np.sum(base_valid) else 0.0
            if positive_points < min_residual_points or positive_ratio < min_residual_ratio:
                row_info["residual_status"] = "skip:invalid_residual"
                row_info["weight"] = 0.0
                point_rows.append(row_info)
                continue

            x = np.log10(freq_seg[positive_mask])
            y_true = np.log10(resid_target[positive_mask])
            y_pred = np.log10(pred_seg[positive_mask])
            row_info["residual_log_rmse"] = float(np.sqrt(np.mean((y_pred - y_true) ** 2)))
            if x.size >= 2:
                slope_true = np.diff(y_true) / np.diff(x)
                slope_pred = np.diff(y_pred) / np.diff(x)
                if slope_true.size:
                    slope_rmse = float(np.sqrt(np.mean((slope_pred - slope_true) ** 2)))
                    if np.isfinite(slope_rmse):
                        row_info["slope_rmse"] = slope_rmse
                        row_info["slope_var"] = float(np.std(slope_true))
            row_info["residual_status"] = "ok"
            point_rows.append(row_info)

        groups = {}
        for row in point_rows:
            if row["residual_status"] != "ok":
                continue
            if not np.isfinite(row["residual_log_rmse"]) or not np.isfinite(row["slope_var"]):
                continue
            groups.setdefault((row["W"], row["L"]), []).append(row)

        for rows in groups.values():
            resid_vals = np.asarray([row["residual_log_rmse"] for row in rows], dtype=float)
            slope_vals = np.asarray([row["slope_var"] for row in rows], dtype=float)
            resid_med = float(np.median(resid_vals))
            slope_med = float(np.median(slope_vals))
            resid_mad = float(np.median(np.abs(resid_vals - resid_med)))
            slope_mad = float(np.median(np.abs(slope_vals - slope_med)))
            for row in rows:
                z_resid = _robust_upper_zscore(row["residual_log_rmse"], resid_med, resid_mad)
                z_slope = _robust_upper_zscore(row["slope_var"], slope_med, slope_mad)
                outlier_score = 0.7 * z_resid + 0.3 * z_slope
                row["outlier_score"] = float(outlier_score)
                row["weight"] = float(_four_band_outlier_weight(outlier_score))

        point_map = {int(row["index"]): row for row in point_rows}
        for rd_idx, rd in enumerate(residual_data):
            row = point_map.get(int(rd_idx))
            if row is None:
                rd["residual_status"] = "skip:unscored"
                rd["outlier_weight"] = 1.0
                rd["point_residual_log_rmse"] = np.nan
                rd["point_slope_var"] = np.nan
                rd["point_flicker_error"] = np.nan
                rd["point_thermal_error"] = np.nan
                rd["point_weighted_flicker_error"] = np.nan
                rd["point_weighted_thermal_error"] = np.nan
                continue
            rd["residual_status"] = str(row["residual_status"])
            rd["outlier_weight"] = float(row["weight"])
            rd["outlier_score"] = float(row["outlier_score"])
            rd["point_residual_log_rmse"] = float(row["residual_log_rmse"]) if np.isfinite(row["residual_log_rmse"]) else np.nan
            rd["point_slope_var"] = float(row["slope_var"]) if np.isfinite(row["slope_var"]) else np.nan
            rd["point_flicker_error"] = float(row["flicker_error"]) if np.isfinite(row["flicker_error"]) else np.nan
            rd["point_thermal_error"] = float(row["thermal_error"]) if np.isfinite(row["thermal_error"]) else np.nan
            rd["point_weighted_flicker_error"] = (
                float(row["weight"] * row["flicker_error"]) if np.isfinite(row["flicker_error"]) else np.nan
            )
            rd["point_weighted_thermal_error"] = (
                float(row["weight"] * row["thermal_error"]) if np.isfinite(row["thermal_error"]) else np.nan
            )

        weighted_flicker_pairs = [
            (float(row["weight"]), float(row["flicker_error"]))
            for row in point_rows
            if np.isfinite(row["flicker_error"]) and np.isfinite(row["weight"]) and row["weight"] > 0.0
        ]
        weighted_log_pairs = [
            (float(row["weight"]), float(row["residual_log_rmse"]))
            for row in point_rows
            if row["residual_status"] == "ok"
            and np.isfinite(row["residual_log_rmse"])
            and np.isfinite(row["weight"])
            and row["weight"] > 0.0
        ]
        slope_rmses = [
            float(row["slope_rmse"])
            for row in point_rows
            if np.isfinite(row["slope_rmse"])
        ]
        thermal_errors = [
            float(row["thermal_error"])
            for row in point_rows
            if np.isfinite(row["thermal_error"])
        ]
        flicker_errors = [value for _, value in weighted_flicker_pairs]
        log_rmses = [value for _, value in weighted_log_pairs]

        def _weighted_mean(pairs):
            if not pairs:
                return np.nan
            weights = np.asarray([w for w, _ in pairs], dtype=float)
            values = np.asarray([v for _, v in pairs], dtype=float)
            if not np.any(weights > 0.0):
                return np.nan
            return float(np.sum(weights * values) / np.sum(weights))

        return {
            "flicker_valid_points": len(flicker_errors),
            "thermal_valid_points": len(thermal_errors),
            "flicker_mean_error": _weighted_mean(weighted_flicker_pairs),
            "thermal_mean_error": float(np.mean(thermal_errors)) if thermal_errors else np.nan,
            "residual_log_rmse": _weighted_mean(weighted_log_pairs),
            "slope_rmse": float(np.mean(slope_rmses)) if slope_rmses else np.nan,
            "unweighted_flicker_mean_error": float(np.mean(flicker_errors)) if flicker_errors else np.nan,
            "unweighted_residual_log_rmse": float(np.mean(log_rmses)) if log_rmses else np.nan,
        }

    def _score_stage1(params):
        slope_rmse = float(_evaluate_candidate(params).get("slope_rmse", np.nan))
        if not np.isfinite(slope_rmse):
            return 1e6
        return slope_rmse

    def _score_stage2(params):
        metrics = _evaluate_candidate(params)
        flicker_log_rmse = float(metrics.get("residual_log_rmse", np.nan))
        if not np.isfinite(flicker_log_rmse):
            return 1e6
        return flicker_log_rmse

    _print_terminal_section("Flicker fitting")
    _print_terminal_subsection("Flicker fitting workflow")
    _print_terminal_item("flicker-valid points", f"{flicker_valid_count}/{len(residual_data)}")
    _print_terminal_item("strategy", "two-stage AF optimization with template-driven noisyNullor expressions")
    noise_bounds = FITTING_CFG["bounds"]["noise_flicker"]
    xl = np.array(noise_bounds["xl"], dtype=float)
    xu = np.array(noise_bounds["xu"], dtype=float)

    kf_lo, af_lo, vkf_lo = xl.tolist()
    kf_hi, af_hi, vkf_hi = xu.tolist()
    kf_exp_bounds = (0.2, 2.6)

    polarity_key = "NMOS" if DEV == "nch" else "PMOS"
    baseline_params = {
        "KF": float(np.clip(POLARITY_DEFAULTS[polarity_key]["KF"], kf_lo, kf_hi)),
        "AF": float(np.clip(POLARITY_DEFAULTS[polarity_key]["AF"], af_lo, af_hi)),
        "V_KF": float(np.clip(POLARITY_DEFAULTS[polarity_key]["V_KF"], vkf_lo, vkf_hi)),
        "KF_EXP": float(np.clip(POLARITY_DEFAULTS[polarity_key]["KF_EXP"], *kf_exp_bounds)),
    }

    def _decode_stage2(x, af_star):
        log_kf, log_vkf, kf_exp = x
        return {
            "KF": 10.0 ** float(log_kf),
            "AF": float(af_star),
            "V_KF": 10.0 ** float(log_vkf),
            "KF_EXP": float(kf_exp),
        }

    def _af_bounds(af_init):
        return max(float(af_lo), float(af_init) - 0.20), min(float(af_hi), float(af_init) + 0.20)

    af_init = float(np.clip(baseline_params["AF"], af_lo, af_hi))
    af_bounds = [_af_bounds(af_init)]

    def _stage1_objective(x):
        params = dict(baseline_params)
        params["AF"] = float(x[0])
        return _score_stage1(params)

    stage1 = differential_evolution(
        _stage1_objective,
        bounds=af_bounds,
        maxiter=max(8, noise_n_gen),
        popsize=8,
        seed=42,
        disp=False,
        workers=1,
        atol=1e-6,
        tol=1e-6,
        polish=True,
    )
    af_star = float(stage1.x[0])
    _print_optimizer_summary("Flicker stage 1", stage1, polish=True)

    stage2_bounds = [
        (math.log10(kf_lo), math.log10(kf_hi)),
        (math.log10(vkf_lo), math.log10(vkf_hi)),
        kf_exp_bounds,
    ]

    def _stage2_objective(x):
        return _score_stage2(_decode_stage2(x, af_star))

    stage2 = differential_evolution(
        _stage2_objective,
        bounds=stage2_bounds,
        maxiter=max(12, noise_n_gen),
        popsize=10,
        seed=42,
        disp=False,
        workers=1,
        atol=1e-6,
        tol=1e-6,
        polish=True,
    )
    _print_optimizer_summary("Flicker stage 2", stage2, polish=True)

    best_params = _decode_stage2(stage2.x, af_star)
    best_metrics = _evaluate_candidate(best_params)
    best_error = float(stage2.fun)

    KF_best = float(best_params["KF"])
    AF_best = float(best_params["AF"])
    V_KF_best = float(best_params["V_KF"])
    KF_EXP_best = float(best_params["KF_EXP"])
    noc_best = float(fixed_noc)

    _print_terminal_section("Final noise summary")
    _print_terminal_item("NoC", f"{noc_best:.6f}")
    _print_terminal_item("KF", f"{KF_best:.6e}")
    _print_terminal_item("AF", f"{AF_best:.6f}")
    _print_terminal_item("V_KF", f"{V_KF_best:.6f}")
    _print_terminal_item("KF_EXP", f"{KF_EXP_best:.6f}")
    _print_terminal_item("Stage1 slope-RMSE", f"{float(stage1.fun):.6f}")
    _print_terminal_item("Residual log-RMSE", f"{float(best_metrics.get('residual_log_rmse', np.nan)):.6f}")
    _print_terminal_item("Stage2 score mode", "pure flicker_residual_log_rmse with fixed thermal-fit NoC")
    _print_terminal_item("Objective score", f"{best_error:.6f}")

    residual_log_rmse = float(best_metrics.get("residual_log_rmse", np.nan))
    residual_equiv_error = (
        float((10.0 ** residual_log_rmse - 1.0) * 100.0)
        if np.isfinite(residual_log_rmse)
        else np.nan
    )
    noise_params = {
        "KF": float(KF_best),
        "AF": float(AF_best),
        "V_KF": float(V_KF_best),
        "KF_EXP": float(KF_EXP_best),
        "NoC": float(noc_best),
        "residual_equiv_error": residual_equiv_error,
    }
    combo_file = None
    if persist_noise_params:
        combo_file = _upsert_combined_fit_file(
            param_tag=param_tag,
            noise_params=noise_params,
            noise_signature_meta=signature_meta,
            source_lib=LIB,
        )
        print(f"\n[OK] Noise parameters saved to {format_display_path(combo_file)}")
    else:
        print("\n[OK] Noise parameters computed for in-memory analysis only")

    return {
        'KF_base': KF_best,
        'AF': AF_best,
        'V_KF': V_KF_best,
        'KF_EXP': KF_EXP_best,
        'NoC': noc_best,
        'log_rmse': float(best_metrics.get("residual_log_rmse", np.nan)),
        'stage1_slope_rmse': float(stage1.fun),
        'objective_score': best_error,
        'residual_data': residual_data,
        'noise_evaluators': {
            'flicker': flicker_func,
            'thermal': thermal_func,
            'gamma': Gamma_func,
            'ic': IC_func,
            'gm': g_m_func,
            'c_iss': c_iss_func,
            'chi': chi_func,
        },
    }

# LIB='.lib "lib\\BSIM\\cr018gpii_v1d0.l" TT'
# LIB='.lib "lib\\log018.l" TT'
def run_complete_fitting(DEV='nch', LIB=None, EKVlib=DEFAULT_TEMPLATE_EKV_LIB,
                         Lmin=FITTING_CFG["gm"]["Lmin"], Lmax=FITTING_CFG["gm"]["Lmax"],
                         Wmin=FITTING_CFG["gm"]["Wmin"], Wmax=FITTING_CFG["gm"]["Wmax"],
                         gridnumL=FITTING_CONTROLS["grid_num"], gridnumW=FITTING_CONTROLS["grid_num"],
                         Npts=FITTING_CFG["gm"]["Npts"], Npts_ID=FITTING_CFG["noise"]["Npts_ID"],
                         fmin=FITTING_CFG["noise"]["fmin"],
                         stage1_n_gen=FITTING_CONTROLS["stage1_n_gen"],
                         stage2_n_gen=FITTING_CONTROLS["stage2_n_gen"],
                         noise_n_gen=FITTING_CONTROLS["noise_n_gen"],
                         model_name=None, corner_name=None, param_tag=None):
    """
    Complete fitting workflow for a single device (NMOS or PMOS)

    This is a convenience function that runs both DC and noise fitting in sequence.

    Parameters:
    -----------
    DEV : str - Device type ('nch' or 'pch')
    LIB : str - BSIM library path
    EKVlib : str - EKV library template path
    Lmin, Lmax : float - Channel length range
    Wmin, Wmax : float - Channel width range
    gridnumL, gridnumW : int - Grid points for L and W
    Npts : int - Number of bias points for DC fitting
    Npts_ID : int - Number of bias points for noise fitting
    fmin : float - Minimum frequency for noise fitting

    Returns:
    --------
    dict - Dictionary with fitting results
    """

    DEV = _normalize_polarity(DEV)
    model_name = model_name or DEV
    corner_name = corner_name or "TT"
    param_tag = param_tag or DEV

    LIB = _require_explicit_bsim_lib_stmt(LIB, "run_complete_fitting")
    LIB = _as_spice_lib_stmt(LIB)

    _print_terminal_section(f"Complete fitting workflow for {DEV.upper()}")

    # Step 1: DC parameter fitting (gm/VGS core, then Ciss)
    _print_terminal_section("Step 1/2: DC parameter fitting (gm/VGS, ciss)")

    _, _, _id_map_unused, traces_dict = gmfitting(
        DEV=DEV,
        LIB=LIB,
        EKVlib=EKVlib,
        Lmin=Lmin, Lmax=Lmax,
        Wmin=Wmin, Wmax=Wmax,
        gridnumL=gridnumL, gridnumW=gridnumW,
        Npts=Npts,
        stage1_n_gen=stage1_n_gen, stage2_n_gen=stage2_n_gen,
        model_name=model_name, corner_name=corner_name, param_tag=param_tag,
    )

    # Step 2: Noise parameter fitting (direct-thermal baseline + flicker)
    _print_terminal_section("Step 2/2: noise parameter fitting (thermal + flicker)")

    noise_results = noisefitting(
        DEV=DEV,
        LIB=LIB,
        EKVlib=EKVlib,
        Lmin=Lmin, Lmax=Lmax,
        Wmin=Wmin, Wmax=Wmax,
        gridnumL=gridnumL, gridnumW=gridnumW,
        Npts_ID=Npts_ID,
        fmin=fmin,
        traces_dict=traces_dict,
        noise_n_gen=noise_n_gen,
        model_name=model_name, corner_name=corner_name, param_tag=param_tag,
    )

    _print_terminal_section(f"[OK] Complete fitting finished for {DEV.upper()}")
    _print_terminal_item("Result file", format_display_path(_ekv_param_file(param_tag, LIB)))
    _print_terminal_item("Trace cache", format_display_path(_trace_cache_file(param_tag, LIB)))
    _print_terminal_item("Generate library command", "python -m BSIM_to_EKV.BSIM_to_EKV_Generate_lib")
    print()

    return {
        'device': DEV,
        'model_name': model_name,
        'corner_name': corner_name,
        'param_tag': param_tag,
        'noise_results': noise_results
    }

if __name__ == "__main__":
    # Example: Complete fitting workflow
    DEV = 'pch'  # Change to 'pch' for PMOS
    LIB = '.lib "lib\\BSIM\\cr018gpii_v1d0_1025.l" TT'

    # Option 1: Use the convenience function (recommended)
    run_complete_fitting(DEV=DEV, LIB=LIB)

    # Option 2: Manual step-by-step (for more control)
    # Step 1: DC parameter fitting
    # print("\n" + "="*60)
    # print("STEP 1: DC PARAMETER FITTING (gmfitting)")
    # print("="*60)
    # gmfitting(DEV=DEV, LIB=LIB)

    # Step 2: Noise parameter fitting
    # print("\n" + "="*60)
    # print("STEP 2: NOISE PARAMETER FITTING (noisefitting)")
    # print("="*60)
    # noisefitting(DEV=DEV, LIB=LIB)

    # Step 3: Generate library using separate script
    # print("\n" + "="*60)
    # print("STEP 3: GENERATE SLICAP LIBRARY")
    # print("="*60)
    # Use: python BSIM_to_EKV_Generate_lib.py
