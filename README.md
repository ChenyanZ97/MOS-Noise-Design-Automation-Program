> [!NOTE]
> To run MOS-NDAP without setting up a source checkout, use the [v1.0.0 portable archives](#from-a-portable-release).

![MOS-NDAP: MOS Noise-Design Automation Program, with a three-terminal gate, drain and source MOS symbol](docs/assets/mos-startup-banner.svg)

MOS-NDAP (MOS Noise-Design Automation Program) sizes MOS input stages for low-noise analog circuits. Given a circuit schematic, a frequency band, and an output-noise budget, it determines the transistor dimensions and bias point for a chosen design objective, such as minimizing noise, bias current, or channel area. It supports both single-device and differential input stages and uses ngspice with BSIM models to verify the resulting design point.

## Highlights

- **Noise allocation:** Use [SLiCAP](https://github.com/SLiCAP/SLiCAP_python) to account for other circuit noise sources and determine the remaining budget for the MOS input stage.
- **Objective-driven sizing:** Find a bias point and device dimensions for the selected objective, at a fixed channel length or across a length sweep. Use a separate lookup-table (LUT) grid to explore trade-offs.
- **Design verification:** Evaluate the selected bias point and noise with [ngspice](https://ngspice.sourceforge.io/), and compare frequency-weighted spectra.
- **BSIM-to-EKV fitting:** Generate fitted EKV libraries from BSIM device models for sizing.

## Workbench

[![Dark MOS-NDAP workbench showing the C-TIA schematic, entered inputs, and calculated fixed-length candidates](docs/assets/trimp-workbench.png)](docs/assets/trimp-workbench.png)

The **Steps**, **Schematic**, **Input summary**, and **Design results** panes keep the circuit, inputs, and calculated candidates visible together. The screenshot shows the included C-TIA case at a fixed channel length of 1.00 µm.

## Run MOS-NDAP

### From source

Install Python 3.14 and [ngspice 45.2](https://ngspice.sourceforge.io/). Run these commands from the source folder, replacing the quoted `<path to …>` placeholder with the absolute path to your simulator executable.

**Windows PowerShell**

```powershell
.\Env\setup_dev.ps1 -Ngspice '<path to ngspice_con.exe>'
.\Env\setup_dev.ps1 -Run
```

**Linux shell**

```bash
bash Env/setup_dev.sh --ngspice '<path to ngspice>'
bash Env/setup_dev.sh --run
```

Setup creates `.venv`, installs [pinned dependencies](requirements.txt), checks ngspice, and saves its path as `[simulator] ngspice` in `settings.ini`. Optional `[paths]` keys set the initial picker folders: `schematic_dir` defaults to `Input_Data/sch` and `case_ini_dir` to `Input_Data/ini`.

See [Third-party notices](docs/THIRD_PARTY_NOTICES.md) for the Log018 model and software dependencies.

Keep your writable project data outside the checkout. To run with a separate workspace, set `MOSNDAP_WORKSPACE` to its absolute path before running the matching setup command with `-Run` or `--run`. To update a clean source checkout, run `git pull --ff-only`. If dependencies change, rerun the platform setup command above before launching.

### From a portable release

Choose the v1.0.0 archive for your platform and extract it in full before launching:

- **Windows x64:** Download the [ZIP archive](https://github.com/ChenyanZ97/MOS-Noise-Design-Automation-Program/releases/download/v1.0.0/MOS-NDAP-v1.0.0-windows-x64.zip), choose **Extract All**, then open `MOS-NDAP.exe` in the extracted folder.
- **Linux x64:** Download the [`.tar.gz` archive](https://github.com/ChenyanZ97/MOS-Noise-Design-Automation-Program/releases/download/v1.0.0/MOS-NDAP-v1.0.0-linux-x64.tar.gz), extract it with `tar -xzf MOS-NDAP-v1.0.0-linux-x64.tar.gz`, then run `./MOS-NDAP` from the extracted folder.

The portable archives bundle Python and ngspice; no separate source setup is needed. GitHub's **Source code** downloads are source snapshots, not runnable portable archives.

**Manual updates:** v1.0.0 does not auto-update. Download the next release's archive for your platform, extract it into a new folder, and launch the new copy using your existing external workspace. If you set `MOSNDAP_WORKSPACE`, keep it set to the same absolute path when launching the new copy.

### Open help and examples

Select **Open HTML help** in the workbench to read the local guide.

The examples include a pre-fitted log018 `nch` / `TT` model. Load `CTIA_log018.ini` or `hearing_loop_log018.ini` directly from `Input_Data/ini` using **Load input data**. Fitting is optional if you want to reproduce the included library.

## Quick start

| Guide | Covers |
| :---: | :---: |
| [BSIM-to-EKV fitting](docs/fitting.md) | Optionally reproduce and inspect the log018 nch / TT library |
| [C-TIA](docs/example-ctia.md) | Run the fixed-length workflow and compare a separate LUT grid |
| [Hearing Loop](docs/example-hearing-loop.md) | Quick run from saved settings, then verify and plot manually |
