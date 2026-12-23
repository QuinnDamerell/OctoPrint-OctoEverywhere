import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

if os.name != "nt":
    from py_installer.Configure import Configure
    from py_installer.Context import Context, OsTypes
    from py_installer.Discovery import Discovery
    from py_installer.OptionalDepsInstaller import OptionalDepsInstaller
    from py_installer.Paths import Paths
    from py_installer.Service import Service
    from py_installer.Uninstall import Uninstall
    from py_installer.Updater import Updater
    from py_installer.Util import Util


@unittest.skipIf(os.name == "nt", "The Linux installer uses the pwd module.")
class TestK1Service(unittest.TestCase):

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.old = self.root / "etc" / "init.d" / "S66octoeverywhere_service"
        self.apps = self.root / "usr" / "apps" / "etc" / "init.d" / self.old.name
        self.old.parent.mkdir(parents=True)
        self.apps.parent.mkdir(parents=True)
        self.context = Context()
        self.context.OsType = OsTypes.K1
        self.context.RepoRootFolder = str(self.root)
        self.context.VirtualEnvPath = str(self.root / "env")
        self.context.MoonrakerConfigFilePath = str(self.root / "printer_data" / "config" / "moonraker.conf")
        self.context.MoonrakerServiceFileName = "S56moonraker_service"
        for patcher in (
            patch.multiple(Paths, CrealityOsServiceFilePath=str(self.old.parent),
                           CrealityOsServiceFilePath_K1Apps=str(self.apps.parent),
                           CrealityOsUserDataPath_K1=str(self.root), SystemdServiceFilePath=str(self.root)),
            patch.object(OptionalDepsInstaller, "TryToInstallDepsAsync"),
            patch.object(OptionalDepsInstaller, "WaitForInstallToComplete"),
            patch.object(Updater, "EnsureCronUpdateJob"),
            patch("py_installer.Updater.Version.GetPluginVersion", return_value="test"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        shell = patch.object(Util, "RunShellCommand", return_value=(0, "", ""))
        self.shell = shell.start()
        self.addCleanup(shell.stop)

    def _Install(self):
        (self.root / "printer_data" / "octoeverywhere-store").mkdir(parents=True)
        with patch.object(Util, "EnsureDirExists"):
            Configure().Run(self.context)
        Service().Install(self.context)

    def test_reinstall_moves_the_service_to_the_persistent_folder(self):
        self.old.touch()
        self._Install()
        self.assertEqual(self.context.ServiceFilePath, str(self.apps))
        self.assertTrue(os.access(self.apps, os.X_OK))
        self.assertFalse(self.old.exists())
        self.shell.assert_called_with(f"{self.apps} start", True)

    def test_missing_apps_folder_keeps_the_old_layout(self):
        self.apps.parent.rmdir()
        self._Install()
        self.assertTrue(self.old.is_file())
        self.assertFalse(self.apps.parent.exists())

    def test_read_only_apps_folder_still_has_moonraker(self):
        (self.apps.parent / self.context.MoonrakerServiceFileName).touch()
        config = Path(self.context.MoonrakerConfigFilePath)
        config.parent.mkdir(parents=True)
        config.touch()
        with patch("py_installer.Paths.tempfile.NamedTemporaryFile", side_effect=PermissionError()):
            pair = Discovery()._K1AndK2FindAllServiceFilesAndPairings(self.context)[0]
            self.assertEqual(pair.ServiceFileName, self.context.MoonrakerServiceFileName)
            self._Install()
        self.assertTrue(self.old.is_file())
        self.assertFalse(self.apps.exists())

    def test_existing_service_in_read_only_apps_folder_stays_in_place(self):
        self.apps.touch()
        with patch("py_installer.Paths.tempfile.NamedTemporaryFile", side_effect=PermissionError()):
            Updater().DoUpdate(self.context)
        self.shell.assert_called_with(f"{self.apps} start", True)
        self.assertFalse(self.old.exists())

    def test_update_across_file_systems_keeps_the_old_file_until_start(self):
        if not os.path.isdir("/dev/shm") or os.stat("/dev/shm").st_dev == self.apps.parent.stat().st_dev:
            self.skipTest("A second file system isn't available.")
        with tempfile.TemporaryDirectory(dir="/dev/shm") as folder:
            old = Path(folder) / self.old.name
            old.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

            def restart(path):
                self.assertEqual(path, str(self.apps))
                self.assertTrue(os.access(path, os.X_OK))
                self.assertEqual(old.read_bytes(), self.apps.read_bytes())

            with patch.object(Paths, "CrealityOsServiceFilePath", folder), \
                 patch.object(Service, "RestartK1Service", side_effect=restart) as restartService:
                Updater().DoUpdate(self.context)
            restartService.assert_called_once_with(str(self.apps))
            self.assertFalse(old.exists())

    def test_staging_failure_leaves_the_service_running(self):
        self.old.touch()
        with patch("py_installer.Service.os.replace", side_effect=OSError("full")), self.assertRaises(OSError):
            Updater().DoUpdate(self.context)
        self.shell.assert_not_called()
        self.assertTrue(self.old.exists())
        self.assertEqual(list(self.apps.parent.iterdir()), [])

    def test_noexec_mount_doesnt_stop_the_old_service(self):
        self.old.touch()
        with patch("py_installer.Service.os.access", side_effect=lambda _, mode: mode != os.X_OK):
            with self.assertRaisesRegex(Exception, "Can't run"):
                Updater().DoUpdate(self.context)
        self.shell.assert_not_called()
        self.assertTrue(self.old.exists())
        self.assertFalse(self.apps.exists())

    def test_start_failure_restarts_the_old_service(self):
        self.old.touch()

        def run(cmd, throwOnError):
            if cmd == f"{self.apps} start" and throwOnError:
                raise RuntimeError("start failed")

        self.shell.side_effect = run
        with self.assertRaisesRegex(RuntimeError, "start failed"):
            Updater().DoUpdate(self.context)
        self.shell.assert_called_with(f"{self.old} start", True)
        self.assertTrue(self.old.exists())
        self.assertFalse(self.apps.exists())

    def test_update_restarts_the_persistent_service_only_once(self):
        self.old.touch()
        self.apps.write_text("new script", encoding="utf-8")
        with patch.object(Service, "RestartK1Service") as restart:
            Updater().DoUpdate(self.context)
        restart.assert_called_once_with(str(self.apps))
        self.assertEqual(self.apps.read_text(encoding="utf-8"), "new script")
        self.assertFalse(self.old.exists())

    def test_uninstall_removes_both_scripts_and_leaves_other_files_alone(self):
        self.old.touch()
        self.apps.touch()
        other = self.apps.with_suffix(".bak")
        other.touch()
        with patch("builtins.input", return_value="y"), patch.object(Uninstall, "DoK1FileCleanup") as cleanup:
            Uninstall().DoUninstall(self.context)
        cleanup.assert_called_once()
        self.assertFalse(self.apps.exists())
        self.assertFalse(self.old.exists())
        self.assertTrue(other.exists())

    def test_uninstall_read_only_service_keeps_the_install_intact(self):
        self.apps.touch()
        with patch("builtins.input", return_value="y"), patch.object(Uninstall, "DoK1FileCleanup") as cleanup, \
             patch("py_installer.Paths.tempfile.NamedTemporaryFile", side_effect=PermissionError()):
            with self.assertRaisesRegex(Exception, "isn't writable"):
                Uninstall().DoUninstall(self.context)
        self.shell.assert_not_called()
        cleanup.assert_not_called()
        self.assertTrue(self.apps.exists())

    def test_debian_service_names_are_case_sensitive(self):
        self.context.OsType = OsTypes.Debian
        names = ["octoeverywhere-Printer.service", "octoeverywhere-printer.service"]
        for name in names:
            (self.root / name).touch()
        # Windows can only store one of the names. Simulate the directory listing on Debian.
        with patch("py_installer.Configure.os.listdir", return_value=names), patch.object(Service, "RestartDebianService") as restart:
            Updater().DoUpdate(self.context)
        self.assertEqual(restart.call_args_list, [call(name, False) for name in names])
