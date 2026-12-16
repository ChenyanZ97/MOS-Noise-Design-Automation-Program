> [!NOTE]
> To run MOS-NDAP without setting up a source checkout, use the [v1.0.1 portable archives](#from-a-portable-release).

![MOS-NDAP: MOS Noise-Design Automation Program, with a three-terminal gate, drain and source MOS symbol](docs/assets/mos-startup-banner.svg)

MOS-NDAP (MOS Noise-Design Automation Program) sizes single-device and differential MOS input stages for low-noise analog circuits. Start with a schematic, frequency band, and output-noise budget. Choose a sizing objective, then verify the resulting geometry, bias, and noise.

## Highlights

- **Noise allocation:** Use [SLiCAP](https://github.com/SLiCAP/SLiCAP_python) to work out how much noise the input stage can contribute.
- **Sizing:** Minimize noise, current, or area at a fixed channel length or across a length sweep. Explore other candidates with a lookup table (LUT).
- **Verification:** Compare [ngspice](https://ngspice.sourceforge.io/) and SLiCAP results at the same design point.
- **BSIM-to-EKV fitting:** Generate fitted EKV libraries from BSIM device models for sizing. The fit matches the supplied BSIM reference model, so its predictive accuracy also depends on the quality of that model over the fitted geometry and bias ranges.

## Workbench

[![Dark MOS-NDAP workbench showing the C-TIA schematic, entered inputs, and calculated fixed-length candidates](docs/assets/trimp-workbench.png)](docs/assets/trimp-workbench.png)

The source checkout's C-TIA example, after sizing at a fixed channel length of 1 µm.

## Run MOS-NDAP

### From source

Install Python 3.14 and [ngspice 45.2](https://ngspice.sourceforge.io/). From the source folder, run the command for your platform with the absolute path to your ngspice executable.

**Windows PowerShell**

```powershell
.\Env\setup_dev.ps1 -Ngspice '<path to ngspice_con.exe>' -Run
```

**Linux shell**

```bash
bash Env/setup_dev.sh --ngspice '<path to ngspice>' --run
```

To keep your project files outside the checkout, set `MOSNDAP_WORKSPACE` to an absolute folder path before launching. Update a Git clone with `git pull --ff-only`; rerun the setup command if dependency versions changed.

### From a portable release

Choose the v1.0.1 archive for your platform and extract it in full before launching:

- **Windows x64:** Download the [ZIP archive](https://github.com/ChenyanZ97/MOS-Noise-Design-Automation-Program/releases/download/v1.0.1/MOS-NDAP-v1.0.1-windows-x64.zip), choose **Extract All**, then open `MOS-NDAP.exe` in the extracted folder.
- **Linux x64:** Download the [`.tar.gz` archive](https://github.com/ChenyanZ97/MOS-Noise-Design-Automation-Program/releases/download/v1.0.1/MOS-NDAP-v1.0.1-linux-x64.tar.gz), extract it with `tar -xzf MOS-NDAP-v1.0.1-linux-x64.tar.gz`, then run `./MOS-NDAP` from the extracted folder.

The portable archives bundle Python and ngspice; no separate source setup is needed. GitHub's **Source code** downloads are source snapshots, not runnable portable archives.

**Manual updates:** v1.0.1 does not auto-update. Download the next release's archive for your platform, extract it into a new folder, and launch the new copy using your existing external workspace. If you set `MOSNDAP_WORKSPACE`, keep it set to the same absolute path when launching the new copy. Updating the app does not replace the examples in an existing workspace.

## Quick start

The quick-start guides below use the CMOS18TT examples in this source checkout. Released archives contain the examples shipped with that release.

Select **Open HTML help** in the workbench for the local guide. To try the source examples, choose **Load input data** in the workbench, then open a file from `Input_Data/ini` in your workspace: [`hearing_loop_CMOS18TT.ini`](Input_Data/ini/hearing_loop_CMOS18TT.ini) for the quickest run, or [`CTIA_CMOS18TT.ini`](Input_Data/ini/CTIA_CMOS18TT.ini) to go step by step. The links show the files; they do not run the examples. Both examples use a pre-fitted model.

If **Load input data** does not list the examples shipped with your copy, keep your current workspace for your projects. To try those examples, start MOS-NDAP with `MOSNDAP_WORKSPACE` set to the absolute path of a new, empty folder.

| Guide | Covers |
| :---: | :---: |
| [Hearing Loop](docs/example-hearing-loop.md) | Run the saved length sweep, then verify and plot |
| [C-TIA](docs/example-ctia.md) | Run the fixed-length workflow and compare a separate LUT grid |
| [BSIM-to-EKV fitting](docs/fitting.md) | Reproduce and inspect the included fit (optional) |

See [Third-party notices](docs/THIRD_PARTY_NOTICES.md) for model and software attribution.
