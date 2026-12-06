from pathlib import Path

import matplotlib.pyplot as plt
import numpy as np
import seaborn as sns

from BSIM_to_EKV.BSIM_to_EKV_Configuration import (
    PHYSICAL_CONSTANTS,
    NOISE_EXTRACTION_CFG,
    signature_header_lines,
    format_display_path,
)

K_BOLTZMANN = PHYSICAL_CONSTANTS["k"]
ABS_TEMP = PHYSICAL_CONSTANTS["t"]
U_THERMAL = PHYSICAL_CONSTANTS["ut"]


def _equiv_percent_from_log_rmse(log_rmse):
    if log_rmse is None or not np.isfinite(log_rmse):
        return np.nan
    return float((10.0 ** float(log_rmse) - 1.0) * 100.0)


def _require_template_noise_evaluators(flicker_results):
    evaluators = flicker_results.get("noise_evaluators")
    if not isinstance(evaluators, dict):
        raise ValueError(
            "Missing template-driven noise evaluators in flicker_results. "
            "Re-run noisefitting with template extraction enabled."
        )
    flicker_eval = evaluators.get("flicker")
    if not callable(flicker_eval):
        raise ValueError("Missing template-driven flicker evaluator in flicker_results.")
    return flicker_eval


def _optional_template_noise_evaluator(flicker_results):
    evaluators = flicker_results.get("noise_evaluators")
    if not isinstance(evaluators, dict):
        return None
    flicker_eval = evaluators.get("flicker")
    return flicker_eval if callable(flicker_eval) else None


def _optional_template_thermal_evaluator(flicker_results):
    evaluators = flicker_results.get("noise_evaluators")
    if not isinstance(evaluators, dict):
        return None
    thermal_eval = evaluators.get("thermal")
    return thermal_eval if callable(thermal_eval) else None


def _noise_param(flicker_results, key, default):
    value = flicker_results.get(key, default)
    try:
        value = float(value)
    except Exception:
        value = float(default)
    if not np.isfinite(value):
        value = float(default)
    return value


def _call_flicker_eval(flicker_eval, ID_val, W, L, freq, KF_base, AF, V_KF, KF_EXP=2.0):
    return np.asarray(
        flicker_eval(ID_val, W, L, freq, KF_base, AF, V_KF, KF_EXP),
        dtype=float,
    )


def _call_thermal_eval(thermal_eval, ID_val, W, L, NoC=1.0):
    try:
        return float(np.asarray(thermal_eval(ID_val, W, L, NoC), dtype=float))
    except TypeError:
        return float(np.asarray(thermal_eval(ID_val, W, L), dtype=float))


def plot_performance_analysis(error_metrics, problem):
    """Plot model performance analysis across device sizes."""
    plt.figure(figsize=(18, 15))

    w_labels = [f"{W*1e6:.1f}um" for W in problem.w_values]
    l_labels = [f"{L*1e6:.3f}um" for L in problem.l_values]

    rmse_data = np.array(
        [[error_metrics[W][L]["combined_rmse"] * 100 for L in problem.l_values] for W in problem.w_values]
    )
    mape_data = np.array(
        [[error_metrics[W][L]["combined_mape"] for L in problem.l_values] for W in problem.w_values]
    )
    gm_mape_data = np.array(
        [[error_metrics[W][L]["gm_mape"] for L in problem.l_values] for W in problem.w_values]
    )
    gb_mape_data = np.array(
        [[error_metrics[W][L].get("gb_mape", np.nan) for L in problem.l_values] for W in problem.w_values]
    )
    vgs_mape_data = np.array(
        [[error_metrics[W][L]["vgs_mape"] for L in problem.l_values] for W in problem.w_values]
    )

    max_mape = np.nanmax([np.nanmax(gm_mape_data), np.nanmax(gb_mape_data), np.nanmax(vgs_mape_data)])
    vmin = 0
    vmax = min(max_mape, max_mape * 1.2)

    plt.subplot(3, 2, 1)
    sns.heatmap(rmse_data, annot=True, fmt=".2f", xticklabels=l_labels, yticklabels=w_labels, cmap="YlGnBu")
    plt.xlabel("Channel Length (L)")
    plt.ylabel("Channel Width (W)")
    plt.title("Combined RMSE (%)")

    plt.subplot(3, 2, 2)
    sns.heatmap(mape_data, annot=True, fmt=".2f", xticklabels=l_labels, yticklabels=w_labels, cmap="YlGnBu")
    plt.xlabel("Channel Length (L)")
    plt.ylabel("Channel Width (W)")
    plt.title("Combined MAPE (%)")

    plt.subplot(3, 2, 3)
    sns.heatmap(
        gm_mape_data,
        annot=True,
        fmt=".2f",
        xticklabels=l_labels,
        yticklabels=w_labels,
        cmap="YlGnBu",
        vmin=vmin,
        vmax=vmax,
    )
    plt.xlabel("Channel Length (L)")
    plt.ylabel("Channel Width (W)")
    plt.title("Transconductance (gm) MAPE (%)")

    plt.subplot(3, 2, 4)
    sns.heatmap(
        gb_mape_data,
        annot=True,
        fmt=".2f",
        xticklabels=l_labels,
        yticklabels=w_labels,
        cmap="YlGnBu",
        vmin=vmin,
        vmax=vmax,
    )
    plt.xlabel("Channel Length (L)")
    plt.ylabel("Channel Width (W)")
    plt.title("Body Effect (gb) MAPE (%)")

    plt.subplot(3, 2, 5)
    sns.heatmap(
        vgs_mape_data,
        annot=True,
        fmt=".2f",
        xticklabels=l_labels,
        yticklabels=w_labels,
        cmap="YlGnBu",
        vmin=vmin,
        vmax=vmax,
    )
    plt.xlabel("Channel Length (L)")
    plt.ylabel("Channel Width (W)")
    plt.title("Gate-Source Voltage (vgs) MAPE (%)")

    params = ["gm", "gb", "vgs"]
    param_titles = ["Transconductance (gm)", "Body Effect (gb)", "Gate-Source Voltage (vgs)"]
    param_mape_avg = []
    for param in params:
        values = [error_metrics[W][L][f"{param}_mape"] for W in problem.w_values for L in problem.l_values]
        param_mape_avg.append(np.mean(values))

    plt.subplot(3, 2, 6)
    bars = plt.bar(param_titles, param_mape_avg)
    plt.ylabel("Average MAPE (%)")
    plt.title("Parameter Error Comparison")
    plt.xticks(rotation=15)
    plt.ylim(0, max(param_mape_avg) * 1.2)
    for bar, val in zip(bars, param_mape_avg):
        plt.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.5, f"{val:.2f}%", ha="center")

    plt.tight_layout()
    plt.suptitle("Model Performance Analysis Across Device Sizes", fontsize=16)
    plt.subplots_adjust(top=0.92)
    plt.show()


def plot_noise_fitting(noise_data, flicker_results, ekv_params, DEV, output_dir, plot_file_name=None):
    """Plot BSIM vs EKV noise curves for representative points."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    KF_base = flicker_results["KF_base"]
    AF = flicker_results["AF"]
    V_KF = flicker_results["V_KF"]
    KF_EXP = _noise_param(flicker_results, "KF_EXP", 2.0)
    NoC = _noise_param(flicker_results, "NoC", 1.0)
    flicker_eval = _require_template_noise_evaluators(flicker_results)
    thermal_eval = _optional_template_thermal_evaluator(flicker_results)

    fig, axes = plt.subplots(2, 3, figsize=(18, 10))
    axes = axes.flatten()
    plot_idx = 0
    max_plots = 6

    records = list(flicker_results.get("residual_data", []) or [])
    ok_records = [
        record for record in records
        if record.get("flicker_status") == "ok" and record.get("thermal_status") == "ok"
    ]
    ok_records = sorted(
        ok_records,
        key=lambda r: (
            float(r.get("W", np.nan)),
            float(r.get("L", np.nan)),
            float(r.get("IC", np.nan)),
        ),
    )
    if ok_records:
        sample_indices = np.linspace(0, len(ok_records) - 1, min(max_plots, len(ok_records)), dtype=int)
        plot_records = [ok_records[int(idx)] for idx in sample_indices]
    else:
        plot_records = []

    for record in plot_records:
        freq = np.array(record.get("freq", []), dtype=float)
        sv_bsim = np.array(record.get("sv_bsim", []), dtype=float)
        ID_val = float(record.get("ID", np.nan))
        W = float(record.get("W", np.nan))
        L = float(record.get("L", np.nan))
        IC = float(record.get("IC", np.nan))
        fc = float(record.get("fc", np.nan))
        thermal_base = float(record.get("thermal_base", np.nan))
        if freq.size == 0 or sv_bsim.size == 0:
            continue

        if callable(thermal_eval):
            sv_thermal = _call_thermal_eval(thermal_eval, ID_val, W, L, NoC)
        else:
            sv_thermal = NoC * thermal_base
        try:
            sv_flicker = _call_flicker_eval(
                flicker_eval, ID_val, W, L, freq, KF_base, AF, V_KF, KF_EXP
            )
        except Exception:
            sv_flicker = np.full_like(freq, np.nan, dtype=float)
        sv_ekv_total = sv_thermal + sv_flicker

        ax = axes[plot_idx]
        ax.loglog(freq, sv_bsim, "b-", linewidth=2, label="BSIM (sim)")
        ax.loglog(freq, sv_ekv_total, "r--", linewidth=2, label="EKV (thermal+flicker)")
        ax.loglog(freq, sv_thermal * np.ones_like(freq), "g:", linewidth=1.5, label="EKV thermal")
        ax.loglog(freq, sv_flicker, "m:", linewidth=1.5, label="EKV flicker")
        if np.isfinite(fc) and fc > 0.0:
            ax.axvline(fc, color="orange", linestyle="--", alpha=0.6, label=f"fc={fc:.2e}Hz")
        ax.set_xlabel("Frequency (Hz)", fontsize=10)
        ax.set_ylabel(r"$S_v(f)$ [$\mathrm{V}^2/\mathrm{Hz}$]", fontsize=10)
        ax.set_title(f"W={W*1e6:.1f}um, L={L*1e6:.2f}um, IC={IC:.2f}", fontsize=10)
        ax.legend(fontsize=8)
        ax.grid(True, which="both", alpha=0.3)

        plot_idx += 1
        if plot_idx >= max_plots:
            break

    for idx in range(plot_idx, len(axes)):
        axes[idx].axis("off")

    plt.tight_layout()
    plot_file = output_dir / (plot_file_name or f"noise_fitting_{DEV}.png")
    plt.savefig(plot_file, dpi=150, bbox_inches="tight")
    print(f"Saved noise fitting plots to {format_display_path(plot_file)}")
    plt.close()


def _format_report_float(value, fmt):
    try:
        value = float(value)
    except Exception:
        return str(value)
    if not np.isfinite(value):
        return "nan"
    return format(value, fmt)


def _format_report_percent(value):
    try:
        value = float(value)
    except Exception:
        return str(value)
    if not np.isfinite(value):
        return "nan"
    return format(value, ".1f")


def _format_report_weight(value):
    try:
        value = float(value)
    except Exception:
        return str(value)
    if not np.isfinite(value):
        return "nan"
    return f"{value * 100.0:.1f}%"


def _markdown_escape(value):
    text = str(value)
    return text.replace("|", "\\|").replace("\n", "<br>")


def _markdown_table(headers, rows):
    lines = [
        "| " + " | ".join(_markdown_escape(header) for header in headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
    ]
    for row in rows:
        lines.append("| " + " | ".join(_markdown_escape(cell) for cell in row) + " |")
    return lines


def _merge_segment_statuses(residual_status, segment_status):
    residual_status = str(residual_status or "skip:unknown")
    segment_status = str(segment_status or "skip:unknown")
    if residual_status in {"ok", "skip:unknown", "-"}:
        return segment_status
    if segment_status in {"ok", "skip:unknown", "-"}:
        return residual_status
    if residual_status == segment_status:
        return segment_status
    return f"{residual_status};{segment_status}"


def calculate_segmented_rms_errors(
    flicker_results,
    ekv_params,
    DEV,
    output_dir,
    signature_meta=None,
    report_file="auto",
    return_report=False,
    report_title="Segmented Direct-VGS RMS Noise Analysis",
    include_signature=True,
):
    """Report Direct-VGS RMS errors over detected flicker and thermal windows."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    records = list(flicker_results.get("residual_data", []) or [])
    KF_base = float(flicker_results["KF_base"])
    AF = float(flicker_results["AF"])
    V_KF = float(flicker_results["V_KF"])
    KF_EXP = _noise_param(flicker_results, "KF_EXP", 2.0)
    NoC = _noise_param(flicker_results, "NoC", 1.0)
    flicker_eval = _require_template_noise_evaluators(flicker_results)
    thermal_eval = _optional_template_thermal_evaluator(flicker_results)

    print("\n" + "=" * 60)
    print(report_title.upper())
    print("=" * 60)

    def _predict_total(record):
        freq = np.array(record.get("freq", []), dtype=float)
        ID_val = float(record.get("ID", np.nan))
        W = float(record.get("W", np.nan))
        L = float(record.get("L", np.nan))
        thermal_base = float(record.get("thermal_base", np.nan))
        with np.errstate(divide="ignore", invalid="ignore", over="ignore"):
            try:
                sv_flicker = _call_flicker_eval(
                    flicker_eval, ID_val, W, L, freq, KF_base, AF, V_KF, KF_EXP
                )
            except Exception:
                sv_flicker = np.full_like(freq, np.nan, dtype=float)
            if callable(thermal_eval):
                sv_thermal = _call_thermal_eval(thermal_eval, ID_val, W, L, NoC)
            else:
                sv_thermal = NoC * thermal_base
            return sv_thermal + sv_flicker

    def _segment_result(record, segment):
        freq = np.array(record.get("freq", []), dtype=float)
        sv_bsim = np.array(record.get("sv_bsim", []), dtype=float)
        sv_ekv = _predict_total(record)
        mask = np.array(record.get(f"{segment}_mask", []), dtype=bool)
        base_status = str(record.get(f"{segment}_status", "skip:unknown"))
        f_low = float(record.get(f"{segment}_f_low", np.nan))
        f_high = float(record.get(f"{segment}_f_high", np.nan))
        if segment == "thermal":
            f_low = float(record.get("fh", np.nan))
            f_high = float(record.get("fh2", np.nan))

        status = base_status
        vrms_bsim = np.nan
        vrms_ekv = np.nan
        rel_error = np.nan
        residual_me = np.nan
        if status == "ok":
            if mask.size != freq.size:
                status = "skip:window_short"
            elif int(np.sum(mask)) < 2:
                status = "skip:window_short"
            else:
                freq_int = freq[mask]
                bsim_int = sv_bsim[mask]
                ekv_int = sv_ekv[mask]
                if np.any(~np.isfinite(bsim_int)) or np.any(~np.isfinite(ekv_int)):
                    status = "skip:nonfinite_spectrum"
                elif np.any(bsim_int < 0.0) or np.any(ekv_int < 0.0):
                    status = "skip:negative_spectrum"
                else:
                    bsim_integral = np.trapezoid(bsim_int, freq_int)
                    ekv_integral = np.trapezoid(ekv_int, freq_int)
                    if (
                        not np.isfinite(bsim_integral)
                        or not np.isfinite(ekv_integral)
                        or bsim_integral <= 0.0
                        or ekv_integral < 0.0
                    ):
                        status = "skip:invalid_integral"
                    else:
                        vrms_bsim = float(np.sqrt(bsim_integral))
                        vrms_ekv = float(np.sqrt(ekv_integral))
                        rel_error = float(abs(vrms_ekv - vrms_bsim) / vrms_bsim * 100.0)
                        if not np.isfinite(rel_error):
                            status = "skip:invalid_integral"
                        else:
                            if segment == "flicker":
                                residual_me = _equiv_percent_from_log_rmse(
                                    record.get("point_residual_log_rmse", np.nan)
                                )
                            else:
                                positive_mask = (
                                    np.isfinite(freq_int)
                                    & np.isfinite(bsim_int)
                                    & np.isfinite(ekv_int)
                                    & (freq_int > 0.0)
                                    & (bsim_int > 0.0)
                                    & (ekv_int > 0.0)
                                )
                                if int(np.sum(positive_mask)) >= 2:
                                    y_true = np.log10(bsim_int[positive_mask])
                                    y_pred = np.log10(ekv_int[positive_mask])
                                    thermal_log_rmse = float(np.sqrt(np.mean((y_pred - y_true) ** 2)))
                                    residual_me = _equiv_percent_from_log_rmse(thermal_log_rmse)

        return {
            "W": float(record.get("W", np.nan)),
            "L": float(record.get("L", np.nan)),
            "IC": float(record.get("IC", np.nan)),
            "VGS": float(record.get("vgs_realized", record.get("vgs_input", np.nan))),
            "f_low": f_low,
            "f_high": f_high,
            "vrms_bsim": vrms_bsim,
            "vrms_ekv": vrms_ekv,
            "rel_error": rel_error,
            "residual_me": residual_me,
            "weight": float(record.get("outlier_weight", np.nan)),
            "weighted_rel_error": (
                float(record.get("outlier_weight", np.nan) * rel_error)
                if np.isfinite(rel_error) and np.isfinite(float(record.get("outlier_weight", np.nan)))
                else np.nan
            ),
            "weighted_residual_me": (
                float(record.get("outlier_weight", np.nan) * residual_me)
                if np.isfinite(residual_me) and np.isfinite(float(record.get("outlier_weight", np.nan)))
                else np.nan
            ),
            "status": _merge_segment_statuses(str(record.get("residual_status", "skip:unknown")), status),
        }

    flicker_rows = [_segment_result(record, "flicker") for record in records]
    thermal_rows = [_segment_result(record, "thermal") for record in records]

    def _valid_errors(rows):
        return [row["rel_error"] for row in rows if row["status"] == "ok" and np.isfinite(row["rel_error"])]

    flicker_errors = _valid_errors(flicker_rows)
    thermal_errors = _valid_errors(thermal_rows)

    if report_file == "auto":
        report_file = output_dir / f"segmented_rms_errors_{DEV}.md"
    elif report_file is not None:
        report_file = Path(report_file)

    report_lines = [f"## {report_title}"]
    if include_signature:
        for line in signature_header_lines(signature_meta):
            report_lines.append(str(line))
        report_lines.append("")

    report_lines.extend(
        [
            "This report uses Direct-VGS noise extraction only.",
            "",
            "Flicker RMS is integrated over `fmin ~ fc/10`, where `fc` is inferred from the BSIM thermal tail.",
            "Thermal RMS is integrated over `fh ~ fh2`, where `fh~fh2` is the detected high-frequency BSIM white-noise tail.",
            "Skipped rows are excluded from statistics.",
            "",
            "### Fitting Window Summary",
        ]
    )
    summary_rows = [
        ["Total bias points", len(records)],
        ["Flicker-valid points", len(flicker_errors)],
        ["Thermal-valid points", len(thermal_errors)],
        ["Skipped flicker points", len(records) - len(flicker_errors)],
        ["Skipped thermal points", len(records) - len(thermal_errors)],
        ["NoC", _format_report_float(NoC, ".3e")],
    ]
    report_lines.extend(_markdown_table(["Metric", "Value"], summary_rows))
    report_lines.append("")
    report_lines.extend(
        [
            "### Abbreviations",
            "- `RMSE`: root mean square error",
            "- `MAPE`: mean absolute percentage error",
            "- `ME`: mean error",
            "",
        ]
    )

    def _weighted_mean(values, weights):
        values = np.asarray(values, dtype=float)
        weights = np.asarray(weights, dtype=float)
        valid_mask = np.isfinite(values) & np.isfinite(weights) & (weights > 0.0)
        if not np.any(valid_mask):
            return np.nan
        return float(np.sum(values[valid_mask] * weights[valid_mask]) / np.sum(weights[valid_mask]))

    def _valid_stat_rows(rows):
        return [
            row for row in rows
            if row["status"] == "ok"
            and np.isfinite(row.get("weight", np.nan))
            and row.get("weight", np.nan) > 0.0
            and (np.isfinite(row.get("rel_error", np.nan)) or np.isfinite(row.get("residual_me", np.nan)))
        ]

    def _append_stats(title, rows, rms_label, residual_label):
        report_lines.append(f"### {title}")
        valid_rows = _valid_stat_rows(rows)
        if not valid_rows:
            report_lines.append("> No valid finite RMS points.")
            report_lines.append("")
            return
        weights = [row["weight"] for row in valid_rows]
        weighted_rms_mean = _weighted_mean([row.get("rel_error", np.nan) for row in valid_rows], weights)
        weighted_residual_mean = _weighted_mean([row.get("residual_me", np.nan) for row in valid_rows], weights)
        stat_rows = [
            [rms_label, _format_report_percent(weighted_rms_mean)],
            [residual_label, _format_report_percent(weighted_residual_mean)],
        ]
        report_lines.extend(_markdown_table(["Metric", "Value"], stat_rows))
        report_lines.append("")

    def _append_detail(title, rows):
        report_lines.append(f"### {title}")
        headers = [
            "W (um)",
            "L (um)",
            "IC",
            "VGS (V)",
            "f_low (Hz)",
            "f_high (Hz)",
            "Vrms BSIM (V)",
            "Vrms EKV (V)",
            "RMS Error (%)",
            "Residual ME (%)",
            "Weight",
            "Weighted RMS Error (%)",
            "Weighted Residual ME (%)",
            "Status",
        ]
        detail_rows = []
        for row in rows:
            detail_rows.append(
                [
                    _format_report_float(row["W"] * 1e6, ".3e"),
                    _format_report_float(row["L"] * 1e6, ".3e"),
                    _format_report_float(row["IC"], ".3e"),
                    _format_report_float(row["VGS"], ".3e"),
                    _format_report_float(row["f_low"], ".3e"),
                    _format_report_float(row["f_high"], ".3e"),
                    _format_report_float(row["vrms_bsim"], ".3e"),
                    _format_report_float(row["vrms_ekv"], ".3e"),
                    _format_report_percent(row["rel_error"]),
                    _format_report_percent(row.get("residual_me", np.nan)),
                    _format_report_weight(row.get("weight", np.nan)),
                    _format_report_percent(row.get("weighted_rel_error", np.nan)),
                    _format_report_percent(row.get("weighted_residual_me", np.nan)),
                    row["status"],
                ]
            )
        report_lines.extend(_markdown_table(headers, detail_rows))
        report_lines.append("")

    _append_stats(
        "Flicker RMS Noise Statistics",
        flicker_rows,
        "Mean Weighted RMS Error (%)",
        "Mean Weighted Residual ME (%)",
    )
    _append_detail("Flicker Noise Detail", flicker_rows)
    _append_stats(
        "Thermal RMS Noise Statistics",
        thermal_rows,
        "Mean Weighted RMS Error (%)",
        "Mean Weighted Residual ME (%)",
    )
    _append_detail("Thermal Noise Detail", thermal_rows)

    print(f"Flicker valid RMS points: {len(flicker_errors)}")
    flicker_stat_rows = _valid_stat_rows(flicker_rows)
    flicker_weighted_rms = _weighted_mean(
        [row.get("rel_error", np.nan) for row in flicker_stat_rows],
        [row.get("weight", np.nan) for row in flicker_stat_rows],
    )
    flicker_weighted_residual = _weighted_mean(
        [row.get("residual_me", np.nan) for row in flicker_stat_rows],
        [row.get("weight", np.nan) for row in flicker_stat_rows],
    )
    if np.isfinite(flicker_weighted_rms):
        print(f"  RMS Flicker ME:      {_format_report_percent(flicker_weighted_rms)}%")
    if np.isfinite(flicker_weighted_residual):
        print(f"  Residual Flicker ME: {_format_report_percent(flicker_weighted_residual)}%")
    print(f"Thermal valid RMS points: {len(thermal_errors)}")
    thermal_stat_rows = _valid_stat_rows(thermal_rows)
    thermal_weighted_rms = _weighted_mean(
        [row.get("rel_error", np.nan) for row in thermal_stat_rows],
        [row.get("weight", np.nan) for row in thermal_stat_rows],
    )
    thermal_weighted_residual = _weighted_mean(
        [row.get("residual_me", np.nan) for row in thermal_stat_rows],
        [row.get("weight", np.nan) for row in thermal_stat_rows],
    )
    if np.isfinite(thermal_weighted_rms):
        print(f"  RMS Thermal ME:      {_format_report_percent(thermal_weighted_rms)}%")
    if np.isfinite(thermal_weighted_residual):
        print(f"  Residual Thermal ME: {_format_report_percent(thermal_weighted_residual)}%")
    print("=" * 60)

    if report_file is not None:
        report_file.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
        print(f"Segmented RMS errors saved to {format_display_path(report_file)}")

    result = {"flicker": flicker_rows, "thermal": thermal_rows}
    if return_report:
        return result, report_lines
    return result
