# Hearing Loop: quick run from saved settings

[BSIM-to-EKV fitting](fitting.md) · [Source setup](../README.md#from-source)

This example uses the included pre-fitted model. Load the case directly; [fitting log018 nch / TT](fitting.md) is optional if you want to reproduce the library. Use the saved differential input-stage case to run a logarithmic length scan.

## 1. Load the saved case

Choose **Load input data** and open [`hearing_loop_log018.ini`](../Input_Data/ini/hearing_loop_log018.ini). Keep [`HearingLoop.slicap_sch`](../Input_Data/sch/HearingLoop.slicap_sch), its [style](../Input_Data/sch/HearingLoop.slicap_sch.ini), and its [symbols](../Input_Data/sch/HearingLoop.slicap_sch.symbols) together. The schematic should load with source `V1`, detector `V(out)`, and nullor `N1`. Wait for the initial schematic check to finish before executing the design.

## 2. Execute the saved design

Choose **Execute design**. In **Run summary**, review the application (20 Hz–20 kHz, DIN A weighting, 20 µV weighted RMS target, `r = 0.7`), two input devices (3 µA total, 1.5 µA per device, no area cap), the log018 `nch` / `TT` process, and the saved five-point logarithmic scan from 0.8 to 21 µm. Choose **RUN**.

<p align="center">
  <a href="assets/quick-start/hearing-loop-run-summary.png"><img src="assets/quick-start/hearing-loop-run-summary.png" width="760" alt="Hearing Loop Run summary with DIN A weighting, differential input and five logarithmic length samples"></a>
</p>

Before running, confirm the five-point logarithmic scan from 0.8 to 21 µm and the 3 µA total-stage cap for the differential pair.

**Execute design** runs application analysis, process assessment, and algorithmic design. Check **Design results** for scan candidates, then verify and plot manually.

<p align="center">
  <a href="assets/quick-start/hearing-loop-design-results.png"><img src="assets/quick-start/hearing-loop-design-results.png" width="690" alt="Hearing Loop sizing results with strategy, RMS, current per device, and channel length"></a>
</p>

The Lowest IAP row shows `L = 4.10e-06 m` (4.10 µm, the third sampled length) and 1.50 µA per device.

## 3. Verify and plot manually

Open **Select and verify design**, choose **Lowest IAP [Algorithmic]**, keep VDS = 0.9 V, VSB = 0 V, and **Automatically adapt M** enabled, then choose **RUN**. Check the verification status, geometry, fingers, and RMS for both models.

Open **Plot spectra**, select that verification under **Verified data**, enable **SLiCAP weighted spectrum** and **NGspice weighted spectrum**, then choose **RUN** to overlay the two DIN A-weighted output spectra.

## Reference run: Lowest IAP

These values and spectra are from an earlier fit.

<table align="center">
  <thead>
    <tr>
      <th scope="col" align="center">Result</th>
      <th scope="col" align="center">Value</th>
    </tr>
  </thead>
  <tbody>
    <tr>
      <td align="center">Selected length L</td>
      <td align="center">4.098780306 µm</td>
    </tr>
    <tr>
      <td align="center">Total width per device</td>
      <td align="center">1461.808268 µm</td>
    </tr>
    <tr>
      <td align="center">Verification width per finger</td>
      <td align="center">97.453885 µm</td>
    </tr>
    <tr>
      <td align="center">Verification fingers per device</td>
      <td align="center">15</td>
    </tr>
    <tr>
      <td align="center">Current per device</td>
      <td align="center">1.500000 µA</td>
    </tr>
    <tr>
      <td align="center">VGS, EKV / BSIM</td>
      <td align="center">0.247220 / 0.230348 V</td>
    </tr>
    <tr>
      <td align="center">Allocated weighted RMS ceiling</td>
      <td align="center">16.9604 µV</td>
    </tr>
    <tr>
      <td align="center">SLiCAP / EKV weighted RMS</td>
      <td align="center"><strong>16.9604 µV</strong></td>
    </tr>
    <tr>
      <td align="center">ngspice / BSIM weighted RMS</td>
      <td align="center"><strong>16.6996 µV</strong></td>
    </tr>
  </tbody>
</table>

Both models met the checked limits. EKV reached the allocated ceiling and per-device current cap to numerical precision; the ngspice / BSIM RMS was 1.54% lower. Each RMS value includes both input devices.

<p align="center">
  <a href="assets/hearing-loop-weighted.png"><img src="assets/hearing-loop-weighted.png" width="680" alt="Hearing Loop DIN A-weighted output amplitude spectra from SLiCAP and ngspice"></a>
</p>

Recorded spectra for the selected differential design. The archived legend says “BSIM4”; the ngspice trace uses the log018 BSIM3 deck.
