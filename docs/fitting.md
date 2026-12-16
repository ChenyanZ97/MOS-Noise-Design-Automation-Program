# BSIM-to-EKV fitting

[Source setup](../README.md#from-source) · [C-TIA](example-ctia.md) · [Hearing Loop](example-hearing-loop.md)

Both examples use the pre-fitted CMOS18TT `nch` / `TT` model. Follow these steps only if you want to reproduce it. If the library has no process-corner sections, MOS-NDAP lists its models under TT by default.

## 1. Open the converter and parse CMOS18TT

In the workbench, open **Edit CMOS process data**, then select **Add / Edit model library data**.

Choose **Browse**, select `lib/BSIM/CMOS18TT.lib`, and choose **Read BSIM lib**. When reading finishes, choose **Parse BSIM lib** and check that `nch` / `TT` is available.

<p align="center">
  <a href="assets/cmos18tt-parser.png"><img src="assets/cmos18tt-parser.png" width="680" alt="BSIM-to-EKV converter with CMOS18TT selected"></a>
</p>

## 2. Review Settings

Expand **Settings** and compare the displayed defaults with the reference settings below. Leave matching fields blank.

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

## 3. Fit only nch / TT

Under **Transistors for fitting**, check **TT** in the **nch** row and leave all other boxes clear. Choose **Start fitting**. In the single **Fitting Preview** row, enter **Wmin** = `2.2e-7`, **Wmax** = `1.01e-4`, **Lmin** = `1.8e-7`, and **Lmax** = `4e-6` (all in metres). Choose **Confirm fitting** to start the simulator and optimizer.

<p align="center">
  <a href="assets/quick-start/fitting-nch-tt.png"><img src="assets/quick-start/fitting-nch-tt.png" width="850" alt="CMOS18TT transistor combinations with only nch TT checked"></a>
</p>

<p align="center">
  <a href="assets/quick-start/fitting-preview.png"><img src="assets/quick-start/fitting-preview.png" width="780" alt="Fitting Preview showing the four user-entered CMOS18TT geometry bounds"></a>
</p>

## 4. Inspect and reuse the fit

Expand **Fitting results** and look for a successful `nch` / `TT` row. Right-click it: **View fitting data** opens the parameter report, **View output lib** opens the stored EKV library, and **View fitting graph** opens the comparison plot when available. **View ini file** shows the interface metadata for the combination; use **View failure info** if the fit failed.

<p align="center">
  <a href="assets/quick-start/fitting-stored-results.png"><img src="assets/quick-start/fitting-stored-results.png" width="850" alt="Stored CMOS18TT nch TT result marked SUCCESS"></a>
</p>

The reference fit finished successfully for `nch` / `TT`.

<p align="center">
  <a href="assets/cmos18tt-noise-fit.png"><img src="assets/cmos18tt-noise-fit.png" width="850" alt="Reference CMOS18TT BSIM3 and EKV noise fit across six sampled operating points"></a>
</p>

The reference fit compares simulated BSIM3 noise with the fitted EKV thermal and flicker components. The fit report gives mean weighted RMS voltage errors of 45.4% for flicker and 10.9% for thermal noise over the respective integration bands. The mean weighted gm RMSE was 3.17%; the mean per-geometry RMSE was 26.56 mV for VGS and 13.86% for ciss.

To use the fit in a design, return to **Edit CMOS process data**, select `lib/BSIM/CMOS18TT.lib` and `nch` / `TT`, then choose **RUN**.

## Model identification

The [`lib/BSIM/CMOS18TT.lib`](../lib/BSIM/CMOS18TT.lib) header identifies a 180 nm CMOS teaching deck by Peter Kinget with contributions by Ali Niknejad. The model cards specify BSIM3 version 3.1. See [Third-party notices](THIRD_PARTY_NOTICES.md).
