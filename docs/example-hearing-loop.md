# Hearing Loop: quick run from saved settings

[BSIM-to-EKV fitting](fitting.md) · [Source setup](../README.md#from-source)

Run a saved logarithmic length sweep for a differential input stage, then verify and plot the selected design. The example uses the pre-fitted CMOS18TT model, so [fitting](fitting.md) is optional.

## 1. Load the saved case

Choose **Load input data** and open [`hearing_loop_CMOS18TT.ini`](../Input_Data/ini/hearing_loop_CMOS18TT.ini). Wait for the Hearing Loop schematic to appear and its check to finish. The saved source is `V1`, the detector is `V(out)`, and the target nullor is `N1`.

## 2. Execute the saved design

Choose **Execute design**. In **Run summary**, review the application (20 Hz–20 kHz, DIN A weighting, 20 µV weighted RMS target, `r = 0.7`), two input devices (3 µA total, 1.5 µA per device, no area cap), the CMOS18TT `nch` / `TT` process, and the saved five-point logarithmic scan from 0.8 to 4 µm. Choose **RUN**.

<p align="center">
  <a href="assets/quick-start/hearing-loop-run-summary.png"><img src="assets/quick-start/hearing-loop-run-summary.png" width="760" alt="Hearing Loop Run summary with DIN A weighting, differential input and five logarithmic length samples"></a>
</p>

Before running, confirm the five-point logarithmic scan from 0.8 to 4 µm and the 3 µA total-stage cap for the differential pair.

**Execute design** runs application analysis, process assessment, and algorithmic design. Check **Design results** for scan candidates, then verify and plot manually.

<p align="center">
  <a href="assets/quick-start/hearing-loop-design-results.png"><img src="assets/quick-start/hearing-loop-design-results.png" width="690" alt="Hearing Loop sizing results with strategy, RMS, current per device, and channel length"></a>
</p>

The Lowest IAP row shows `L = 1.79e-06 m` (1.79 µm, the third sampled length) and 1.50 µA per device. Verify this EKV sizing result with both models in the next step.

## 3. Verify and plot manually

Open **Select and verify design**, choose **Lowest IAP [Algorithmic]**, keep VDS = 0.9 V, VSB = 0 V, and **Automatically adapt M** enabled, then choose **RUN**. Check the verification status, geometry, fingers, and RMS for both models.

<p align="center">
  <a href="assets/quick-start/hearing-loop-verification.png"><img src="assets/quick-start/hearing-loop-verification.png" width="760" alt="Hearing Loop verification table showing that SLiCAP and ngspice met the checked limits"></a>
</p>

Open **Plot spectra**, select that verification under **Verified data**, enable **SLiCAP weighted spectrum** and **NGspice weighted spectrum**, then choose **RUN** to overlay the two DIN A-weighted output spectra.

## Reference run: Lowest IAP

Both simulators completed with CMOS18TT `nch` / nominal `TT` and the saved settings.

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
      <td align="center">1.788854382 µm</td>
    </tr>
    <tr>
      <td align="center">Total width per device</td>
      <td align="center">1991.283292 µm</td>
    </tr>
    <tr>
      <td align="center">Verification width per finger</td>
      <td align="center">99.564165 µm</td>
    </tr>
    <tr>
      <td align="center">Verification fingers per device</td>
      <td align="center">20</td>
    </tr>
    <tr>
      <td align="center">Current per device</td>
      <td align="center">1.500000 µA</td>
    </tr>
    <tr>
      <td align="center">VGS, EKV / BSIM</td>
      <td align="center">0.226332 / 0.200251 V</td>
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
      <td align="center">ngspice / BSIM3 weighted RMS</td>
      <td align="center"><strong>16.8580 µV</strong></td>
    </tr>
  </tbody>
</table>

Both models met the checked limits. EKV reached the allocated ceiling and per-device current cap to numerical precision. The ngspice / BSIM3 RMS was 0.60% below the allocated ceiling, and its VGS was about 0.25 mV above the saved 0.2 V lower bound. Each RMS value includes both input devices.

<p align="center">
  <a href="assets/hearing-loop-weighted.png"><img src="assets/hearing-loop-weighted.png" width="680" alt="Hearing Loop DIN A-weighted output amplitude spectra from SLiCAP and ngspice"></a>
</p>

Recorded spectra for the selected differential design at the third sampled length. The ngspice trace uses the CMOS18TT BSIM3 deck.
