> [!NOTE]
> The source workflow is available in this checkout. The signed-release workflow below describes the launcher when it is supplied separately; this checkout does not provide an installer or a live update channel.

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

### From a signed release

If a signed release is supplied, extract the complete archive to a local folder before running it:

- **Windows:** Extract the ZIP, then open `MOS-NDAP.exe`.
- **Linux:** Extract the `.tar.gz` (for example, `tar -xf <archive>.tar.gz`), then run `./MOS-NDAP` from the extracted folder.

Choose **Update** to approve the first installation. The launcher checks a signed version manifest before accepting code. For a compatible code update, **Update** retrieves and verifies the new version, reuses the installed Python and ngspice, and checks startup. **Skip** opens the installed version without retrieving update code. The installed version can also open offline.

If a candidate cannot start, the launcher keeps or restores the previous working version. A runtime change is reported as requiring a **full update**, not applied as a code-only update. Follow the new full release's installation instructions in that case. Installed code and your writable workspace are separate; updating does not merge into a source checkout or overwrite your project files.

### Open help and examples

Select **Open HTML help** in the workbench to read the local guide.

The examples include a pre-fitted log018 `nch` / `TT` model. Load `CTIA_log018.ini` or `hearing_loop_log018.ini` directly from `Input_Data/ini` using **Load input data**. Fitting is optional if you want to reproduce the included library.

## Quick start

| Guide | Covers |
| :---: | :---: |
| [BSIM-to-EKV fitting](docs/fitting.md) | Optionally reproduce and inspect the log018 nch / TT library |
| [C-TIA](docs/example-ctia.md) | Run the fixed-length workflow and compare a separate LUT grid |
| [Hearing Loop](docs/example-hearing-loop.md) | Quick run from saved settings, then verify and plot manually |
