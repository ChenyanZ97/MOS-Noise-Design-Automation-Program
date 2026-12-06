# BSIM-to-EKV fitting

[Source setup](../README.md#from-source) · [C-TIA](example-ctia.md) · [Hearing Loop](example-hearing-loop.md)

The source includes the raw log018 deck and the pre-fitted `nch` / `TT` model used by both design examples. Load either saved case directly; follow these steps only if you want to reproduce the fit. The included model's usable bounds are W = 0.22–101 µm, L = 0.18–21 µm, and VGS = 0.2–0.6 V.

## 1. Open the converter and parse log018

From an initialized application, open **Edit CMOS process data** → **Add / Edit model library data**. Or run `python -m GUI.BSIM_to_EKV_GUI` from the source folder using the virtual environment's Python.

Choose **Browse**, select `lib/BSIM/log018.l`, then choose **Read BSIM lib**. Once discovery completes, choose **Parse BSIM lib** and check that `nch` / `TT` is available.

<p align="center">
  <a href="assets/log018-parser.png"><img src="assets/log018-parser.png" width="680" alt="Native BSIM-to-EKV converter showing successful log018 parsing"></a>
</p>

The converter after parsing log018.

## 2. Review Settings

Expand **Settings**. For this single-combination run, leave the optional controls blank to use the active [converter configuration](../BSIM_to_EKV/config/EKV_BSIM.ini). Check the displayed values if you have changed that file.

<table align="center">
  <thead>
    <tr>
      <th scope="col" align="center">Control</th>
      <th scope="col" align="center">Shipped setting</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td align="center"><strong>Fitting control</strong></td>
      <td align="center"><strong>Generation</strong>: 3 for each of the three fitting stages; <strong>Grid number</strong>: 6.</td>
    </tr>
    <tr>
      <td align="center"><strong>NGspice simulation</strong></td>
      <td align="center"><strong>Vgs range</strong>: 0.2–0.6 V; <strong>Vdd</strong>: 1.8 V; <strong>Vss</strong>: 0 V; <strong>Vds</strong>: 0.9 V; <strong>Vbs</strong>: 0 V.</td>
    </tr>
    <tr>
      <td align="center"><strong>Sample counts</strong></td>
      <td align="center">50 Vgs samples and 4 noise simulations per device.</td>
    </tr>
  </tbody>
</table>

<p align="center">
  <a href="assets/quick-start/fitting-settings.png"><img src="assets/quick-start/fitting-settings.png" width="850" alt="Converter Settings showing the shipped fitting and simulator defaults"></a>
</p>

In Settings, the dimmed values are the active defaults. Leave the fields blank to use them.

Review the parser-derived geometry bounds in **Fitting Preview**.

## 3. Fit only nch / TT

Under **Transistors for fitting**, check **TT** in the **nch** row and leave all other boxes clear. Choose **Start fitting**. In **Fitting Preview**, check that there is one row and review **Wmin**, **Wmax**, **Lmin**, and **Lmax**. For log018 `nch` / `TT`, the reference auto ranges are W = 0.22–101 µm and L = 0.18–21 µm. Keep the auto values when they match. If bounds are missing or differ, check the selected deck and parser output before proceeding. Choose **Confirm fitting** to start the simulator and optimizer.

<p align="center">
  <a href="assets/quick-start/fitting-nch-tt.png"><img src="assets/quick-start/fitting-nch-tt.png" width="850" alt="Log018 transistor combinations with only nch TT checked"></a>
</p>

Only TT in the nch row is checked; the section header reports `chosen=1`.

## 4. Inspect and reuse the fit

Expand **Fitting results** and look for a successful `nch` / `TT` row. Right-click it: **View fitting data** opens the parameter report, **View output lib** opens the stored EKV library, and **View fitting graph** opens the comparison plot when available. **View ini file** shows the interface metadata for the combination; use **View failure info** if the fit failed.

<p align="center">
  <a href="assets/quick-start/fitting-stored-results.png"><img src="assets/quick-start/fitting-stored-results.png" width="850" alt="Stored log018 nch TT result marked SUCCESS"></a>
</p>

Example of a stored result after an optional fit. The included model does not ship a converter results cache or fitting graph.

The workbench uses the per-combination library `lib/EKV/EKV_log018_nch_TT.lib` and the metadata in `lib/log018.ini`. Back in **Edit CMOS process data**, browse to the original BSIM file `lib/BSIM/log018.l` to reload the metadata. Select `nch` / `TT` and choose **RUN** for process assessment.

## Model identification

The [`lib/BSIM/log018.l`](../lib/BSIM/log018.l) header identifies a 180 nm CMOS deck using BSIM3 v3.2. See the [MIT CSAIL testchip tool-flow tutorial (optional external reference)](https://groups.csail.mit.edu/cag/cagvlsi/toolflow.html).
