"""Reusable setup checks. Run this file directly; no installs or simulation."""
from contextlib import chdir, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SETUP_DIR = Path(__file__).resolve().parents[1]
SOURCE = SETUP_DIR.parent
spec = importlib.util.spec_from_file_location('setup_dev', SETUP_DIR / 'setup_dev.py')
setup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(setup)


class SetupDevTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(dir=os.environ.get('MOSNDAP_WORKSPACE'))
        self.addCleanup(self.temporary.cleanup)
        self.folder = Path(self.temporary.name)
        self.info = dict(executable=sys.executable, version=[3, 14, 3], packages={})
        workspace = patch.object(setup, 'workspace_root', return_value=self.folder)
        workspace.start()
        self.addCleanup(workspace.stop)

    def test_constraints_preserve_all_direct_pins(self):
        constraints = set((SETUP_DIR / 'constraints.txt').read_text().splitlines())
        pins = setup.pinned_requirements()
        self.assertTrue(pins)
        for name, version in pins.items():
            self.assertIn(f'{name}=={version}', constraints)

    def test_python_version_requires_314(self):
        setup.require_python(self.info)
        for version in ([3, 13, 9], [3, 15, 0], [2, 7, 18]):
            with self.subTest(version=version), self.assertRaisesRegex(RuntimeError, 'Python 3.14'):
                setup.require_python(dict(version=version))

    def test_child_environment_removes_interpreter_overrides(self):
        with patch.dict(os.environ, dict(PYTHONHOME='other', PYTHONPATH='other', VIRTUAL_ENV='other')):
            environment = setup.child_environment()
        for key in ('PYTHONHOME', 'PYTHONPATH', 'VIRTUAL_ENV'):
            self.assertNotIn(key, environment)
        self.assertEqual(environment['PYTHONNOUSERSITE'], '1')

    def test_online_install_uses_sibling_constraints_and_pins(self):
        with patch.object(setup, 'run') as run:
            setup.install_dependencies(Path(sys.executable))
        command = run.call_args.args[0]
        self.assertIn(SOURCE / 'requirements.txt', command)
        self.assertIn(SETUP_DIR / 'constraints.txt', command)
        self.assertIn('--disable-pip-version-check', command)
        self.assertNotIn('--no-index', command)

    def test_offline_install_uses_only_native_wheels(self):
        wheelhouse = self.folder / 'wheels'
        wheelhouse.mkdir()
        with patch.object(setup, 'run') as run:
            setup.install_dependencies(Path(sys.executable), wheelhouse)
        self.assertEqual(run.call_args.args[0][-4:],
                         ['--no-index', '--find-links', wheelhouse, '--only-binary=:all:'])

    def test_missing_wheelhouse_does_not_invoke_pip(self):
        with patch.object(setup, 'run') as run, self.assertRaises(FileNotFoundError):
            setup.install_dependencies(Path(sys.executable), self.folder / 'absent')
        run.assert_not_called()

    def test_dependency_mismatch_stops_before_native_checks(self):
        info = dict(self.info, packages={'numpy': 'wrong'})
        with patch.object(setup, 'pinned_requirements', return_value={'numpy': '2.4.3'}), patch.object(
                setup, 'inspect_python', return_value=info), patch.object(setup, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'numpy: expected 2.4.3'):
                setup.check_dependencies(Path(sys.executable))
        run.assert_not_called()

    def test_dependency_checks_keep_pip_check_and_native_imports(self):
        info = dict(self.info, packages={'numpy': '2.4.3'})
        with patch.object(setup, 'pinned_requirements', return_value={'numpy': '2.4.3'}), patch.object(
                setup, 'inspect_python', return_value=info), patch.object(setup, 'run') as run:
            self.assertEqual(setup.check_dependencies(Path(sys.executable)), info)
        self.assertEqual(run.call_args_list[0].args[0][-3:], ['-m', 'pip', 'check'])
        self.assertIn('from PySide6 import QtWidgets', run.call_args_list[1].args[0][-1])

    def test_check_only_does_not_create_install_save_or_launch(self):
        environment = self.folder / 'venv'
        with patch.object(setup, 'check_dependencies', return_value=self.info), patch.object(
                setup, 'check_simulator', return_value={'executable': 'ngspice'}) as simulator, patch.object(
                setup, 'prepare_environment') as prepare, patch.object(setup, 'install_dependencies') as install, patch.object(
                setup.subprocess, 'run') as run, redirect_stdout(io.StringIO()):
            self.assertEqual(setup.main(['--venv', str(environment), '--check-only', '--ngspice', 'chosen']), 0)
        prepare.assert_not_called()
        install.assert_not_called()
        run.assert_not_called()
        simulator.assert_called_once_with('chosen', root=self.folder, folder=environment)
        self.assertFalse(environment.exists())
        self.assertFalse((self.folder / 'settings.ini').exists())

    def test_run_uses_saved_simulator_and_root_gui(self):
        environment = self.folder / 'venv'
        environment.mkdir()
        setup.save_ngspice(self.folder, 'saved-ngspice')
        config = self.folder / 'settings.ini'
        before = config.read_bytes()
        with patch.object(setup, 'check_dependencies', return_value=self.info), patch.object(
                setup, 'check_simulator', return_value={'executable': 'resolved-ngspice'}) as simulator, patch.object(
                setup, 'install_dependencies') as install, patch.object(setup.subprocess, 'run',
                return_value=subprocess.CompletedProcess([], 0)) as run, redirect_stdout(io.StringIO()):
            self.assertEqual(setup.main(['--venv', str(environment), '--run']), 0)
        simulator.assert_called_once_with(None, root=self.folder, folder=environment)
        install.assert_not_called()
        self.assertEqual(run.call_args.args[0], [str(setup.environment_python(environment)), '-s', str(SOURCE / 'GUI.py')])
        self.assertNotIn(setup.CLI_OVERRIDE, run.call_args.kwargs['env'])
        self.assertEqual(config.read_bytes(), before)

    def test_first_setup_saves_to_workspace_without_rewriting_legacy_report(self):
        environment = self.folder / 'venv'
        environment.mkdir()
        legacy = environment / 'mosndap-dev.json'
        legacy.write_text(json.dumps({'ngspice': 'legacy'}), encoding='utf-8')
        before = legacy.read_bytes()
        with patch.object(setup, 'prepare_environment', return_value=Path(sys.executable)), patch.object(
                setup, 'install_dependencies'), patch.object(setup, 'check_dependencies',
                return_value=self.info), patch.object(setup, 'check_simulator',
                return_value={'executable': 'validated'}), redirect_stdout(io.StringIO()):
            self.assertEqual(setup.main(['--venv', str(environment)]), 0)
        self.assertEqual(setup.saved_ngspice(self.folder), 'validated')
        self.assertEqual(legacy.read_bytes(), before)
        self.assertTrue((self.folder / 'SLiCAP/SLiCAP.ini').is_file())

    def test_simulator_explicit_setting_does_not_mutate_environment(self):
        with patch.dict(os.environ, {'MOSNDAP_NGSPICE': 'inherited'}), patch.object(
                setup, 'resolve_ngspice', return_value='chosen-ngspice') as resolve, patch.object(setup, 'smoke_test',
                return_value={'executable': 'chosen-ngspice', 'version': 'ngspice-45.2'}) as smoke:
            setup.check_simulator('chosen', root=self.folder, folder=self.folder)
            self.assertEqual(os.environ['MOSNDAP_NGSPICE'], 'inherited')
        resolve.assert_called_once_with(root=self.folder, explicit='chosen')
        self.assertEqual(smoke.call_args.args[0], 'chosen-ngspice')

    def test_simulator_unsupported_version_rejected(self):
        with patch.object(setup, 'resolve_ngspice', return_value='fake'), patch.object(
                setup, 'smoke_test', return_value={'version': 'ngspice-44'}):
            with self.assertRaisesRegex(RuntimeError, 'requires validated version 45.2'):
                setup.check_simulator(root=self.folder, folder=self.folder)

    def test_explicit_relative_path_uses_invocation_cwd_and_saved_path_uses_workspace(self):
        outside = self.folder / 'invocation cwd'
        workspace = self.folder / 'workspace'
        relative = Path('tools') / 'ngspice_con.exe'
        for base in (outside, workspace):
            (base / relative).parent.mkdir(parents=True)
            (base / relative).touch()
        setup.save_ngspice(workspace, relative)
        with chdir(outside), patch.object(setup, 'smoke_test', return_value={
                'version': 'ngspice-45.2'}) as smoke, patch.dict(os.environ, {}, clear=False):
            os.environ.pop(setup.CLI_OVERRIDE, None)
            setup.check_simulator(str(relative), root=workspace, folder=workspace)
            self.assertEqual(Path(smoke.call_args.args[0]), (outside / relative).resolve())
            setup.check_simulator(root=workspace, folder=workspace)
            self.assertEqual(Path(smoke.call_args.args[0]), (workspace / relative).resolve())

    def test_bare_explicit_command_uses_path_not_workspace(self):
        command = 'ngspice_con.exe'
        executable = self.folder / 'search path' / command
        executable.parent.mkdir()
        executable.touch()
        (self.folder / command).touch()
        setup.save_ngspice(self.folder, command)
        with patch('GUI.runtime.simulator.shutil.which', return_value=str(executable)) as which, patch.object(
                setup, 'smoke_test', return_value={'version': 'ngspice-45.2'}) as smoke, patch.dict(os.environ):
            os.environ.pop(setup.CLI_OVERRIDE, None)
            setup.check_simulator(command, root=self.folder, folder=self.folder)
            which.assert_called_once_with(command)
            self.assertEqual(Path(smoke.call_args.args[0]), executable.resolve())
            self.assertEqual(Path(setup.resolve_ngspice(root=self.folder)), (self.folder / command).resolve())
            self.assertEqual(which.call_count, 1)

    def test_home_workspace_rejected_before_env_setup_or_run(self):
        legacy = self.folder / 'SLiCAP.ini'
        legacy.write_bytes(b'legacy config')
        internal = self.folder / 'SLiCAP/SLiCAP.ini'
        internal.parent.mkdir()
        internal.write_bytes(b'home config')
        with patch.object(Path, 'home', return_value=self.folder), patch.object(
                setup, 'prepare_environment') as prepare, patch.object(setup, 'check_dependencies') as check:
            for mode in ([], ['--run'], ['--check-only']):
                with self.subTest(mode=mode), self.assertRaisesRegex(ValueError, 'collides'):
                    setup.main(['--venv', str(self.folder / 'venv'), *mode])
        prepare.assert_not_called()
        check.assert_not_called()
        self.assertEqual(legacy.read_bytes(), b'legacy config')
        self.assertEqual(internal.read_bytes(), b'home config')
        self.assertFalse((self.folder / 'settings.ini').exists())

    def test_run_and_check_only_are_mutually_exclusive(self):
        with redirect_stdout(io.StringIO()), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
            setup.main(['--run', '--check-only'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
