# C-TIA: fixed-length design

[BSIM-to-EKV fitting](fitting.md) · [Source setup](../README.md#from-source)

This example uses the included pre-fitted model. Load the case directly; [fitting log018 nch / TT](fitting.md) is optional if you want to reproduce the library. Run the capacitive-source transimpedance amplifier (C-TIA) one step at a time, then compare an algorithmic candidate with a separate look-up table (LUT) grid.

## 1. Load the saved case

Choose **Load input data** and open [`CTIA_log018.ini`](../Input_Data/ini/CTIA_log018.ini). Wait for the schematic to appear. Keep [`Trimp.slicap_sch`](../Input_Data/sch/Trimp.slicap_sch), its [style](../Input_Data/sch/Trimp.slicap_sch.ini), and its [symbols](../Input_Data/sch/Trimp.slicap_sch.symbols) together. Loading fills the inputs, but does not calculate results.

<p align="center">
  <a href="assets/quick-start/ctia-loaded.png"><img src="assets/quick-start/ctia-loaded.png" width="650" alt="Trimp schematic shown after loading CTIA_log018.ini"></a>
</p>

The Trimp schematic in the preview confirms that the C-TIA case loaded.

## 2. Check and run the application

Open **Edit application data**. In **Schematic configurations**, check source `I1`, detector `V_out` (the UI label for `V(out)`), and target nullor `N1`. If you change the configuration, use **Save and check** and resolve any errors before continuing.

<p align="center">
  <a href="assets/quick-start/ctia-schematic-configuration.png"><img src="assets/quick-start/ctia-schematic-configuration.png" width="650" alt="C-TIA schematic configuration with I1 source, V(out) detector and N1 nullor"></a>
</p>

Confirm source `I1`, detector `V_out` (meaning `V(out)`), and nullor `N1` before running the application.

Keep the band at 100 kHz–100 MHz (50 points/decade, 300 K), with correlated double sampling (CDS) at 100 ns followed by a 10 MHz second-order Butterworth low-pass. Check the 500 µV weighted RMS target, noise-power allocation `r = 0.8`, one input device, 1 mA current limit, and no area cap. Choose **RUN** and check the application status before opening process data.

<p align="center">
  <a href="assets/quick-start/ctia-application.png"><img src="assets/quick-start/ctia-application.png" width="850" alt="C-TIA application inputs showing the frequency band, noise weighting and budget"></a>
</p>

Check the frequency band, CDS and low-pass filters, and the 500 µV output noise target.

## 3. Assess the CMOS process

Open **Edit CMOS process data**. Check `lib/BSIM/log018.l`, `nch` / `TT`, channel **N**, and library type **lib**. The saved process bounds are 0.22 µm minimum width, 101 µm maximum finger width, 0.18–21 µm length, and 0.2–0.6 V for `|VGS|`. Choose **RUN** and check the process status and noise assessment in **Design results**.

<p align="center">
  <a href="assets/quick-start/ctia-process.png"><img src="assets/quick-start/ctia-process.png" width="760" alt="C-TIA CMOS process dialog with the selected log018 nch TT model and bounds"></a>
</p>

Look for log018.l, nch / TT, and the 0.2–0.6 V drive range.

## 4. Run fixed-length algorithmic design

Open **Algorithmic automation set-up**. Leave **Enable L scan** unchecked and set **Fixed L** to `1e-6` m (1 µm). Choose **RUN**, then confirm the fixed length in **Run summary** and choose **RUN** again. Find the algorithmic **Lowest IAP** (current–area product) candidate in **Design results**; this is the reference candidate below.

<p align="center">
  <a href="assets/quick-start/ctia-fixed-length.png"><img src="assets/quick-start/ctia-fixed-length.png" width="340" alt="Algorithmic automation with the C-TIA length fixed at 1 micrometre"></a>
</p>

Leave Enable L scan off so every candidate uses the same 1 µm length.

<p align="center">
  <a href="assets/quick-start/ctia-lowest-iap.png"><img src="assets/quick-start/ctia-lowest-iap.png" width="802" alt="C-TIA fixed-length results table with the Lowest IAP candidate at one micrometre"></a>
</p>

Use the Lowest IAP row as the fixed-length reference: about 6.79 µA and 18.7 µm total width per device.

## 5. Explore the LUT design space

Open **LUT design space** manually. Only **Enable current limit I_spec** and **Enable specified VGS bounds** should be checked. They inherit the 1 mA per-device ceiling and the 0.2–0.6 V `|VGS|` window, respectively. Leave **Enable area limit A_spec**, **Enable default VGS bounds**, and **Use L range from algorithmic automation** unchecked. The LUT scans length independently; the algorithmic reference remains fixed at 1 µm.

Confirm the saved ranges: W = `2e-6` to `1e-3` m, L = `1e-6` to `1e-5` m, and Ids = `1e-6` to `1e-3` A. At 50 points/decade on each axis, the dialog should show 1,047,336 points before filtering. Choose **RUN**.

<p align="center">
  <a href="assets/quick-start/ctia-lut-settings.png"><img src="assets/quick-start/ctia-lut-settings.png" width="780" alt="C-TIA LUT settings with independent length bounds and a 1,047,336-point estimate"></a>
</p>

The unfiltered grid has 151 current, 136 width, and 51 length samples.

Inspect the LUT result table and use **RMS <** / **RMS >** to reach the weighted RMS band from 3.60e-4 to 3.90e-4 V. To verify a populated map cell separately, click it and choose **Select and verify this data point**. Compare its width, length, current, and RMS with the algorithmic candidate.

<p align="center">
  <a href="assets/quick-start/ctia-lut-map.png"><img src="assets/quick-start/ctia-lut-map.png" width="850" alt="C-TIA width-versus-length LUT map for the 3.60e-4 to 3.90e-4 V weighted RMS band, with a drain-current color scale"></a>
</p>

The reference run retained 102,938 points. In Bin 5 of 7, each colored cell shows the lowest per-device drain current for that width, length, and RMS band.

## 6. Verify and plot

Open **Select and verify design** and choose **Lowest IAP [Algorithmic]**, not the LUT result. Check the filled W, L and Ids, keep VDS = 0.9 V, VSB = 0 V and **Automatically adapt M** enabled, then choose **RUN**. Check the verification status and compare the two weighted RMS values.

<p align="center">
  <a href="assets/quick-start/ctia-verification.png"><img src="assets/quick-start/ctia-verification.png" width="802" alt="C-TIA verification table comparing SLiCAP and ngspice weighted RMS for Lowest IAP"></a>
</p>

Compare the SLiCAP and ngspice weighted RMS rows.

Open **Plot spectra**, select that verification under **Verified data**, check **SLiCAP weighted spectrum** and **NGspice weighted spectrum**, and choose **RUN**. The plot overlays the two weighted output amplitude spectra at the verified bias and geometry.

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
      <td align="center">1.000000000 µm</td>
    </tr>
    <tr>
      <td align="center">Total width per device</td>
      <td align="center">18.691236 µm</td>
    </tr>
    <tr>
      <td align="center">Verification width per finger</td>
      <td align="center">18.691236 µm</td>
    </tr>
    <tr>
      <td align="center">Verification fingers per device</td>
      <td align="center">1</td>
    </tr>
    <tr>
      <td align="center">Current per device</td>
      <td align="center">6.785781 µA</td>
    </tr>
    <tr>
      <td align="center">VGS, EKV / BSIM</td>
      <td align="center">0.438329 / 0.442468 V</td>
    </tr>
    <tr>
      <td align="center">Allocated weighted RMS ceiling</td>
      <td align="center">447.214 µV</td>
    </tr>
    <tr>
      <td align="center">SLiCAP / EKV weighted RMS</td>
      <td align="center"><strong>447.214 µV</strong></td>
    </tr>
    <tr>
      <td align="center">ngspice / BSIM weighted RMS</td>
      <td align="center"><strong>342.500 µV</strong></td>
    </tr>
  </tbody>
</table>

Both models met the checked limits. EKV reached the allocated ceiling to numerical precision; the ngspice / BSIM RMS was 23.41% lower.

<p align="center">
  <a href="assets/ctia-weighted.png"><img src="assets/ctia-weighted.png" width="680" alt="C-TIA weighted output amplitude spectra from SLiCAP and ngspice"></a>
</p>

Recorded spectra at the selected 1 µm design. The archived legend says “BSIM4”; the ngspice trace uses the log018 BSIM3 deck.
