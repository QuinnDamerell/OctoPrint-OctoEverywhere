import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import call, patch

from py_installer.Context import OsTypes
from py_installer.Paths import Paths
from py_installer.Service import Service
from py_installer.Updater import Updater
from py_installer.Util import Util
from py_installer.OptionalDepsInstaller import OptionalDepsInstaller


class TestK1ReviewFixes(unittest.TestCase):

    def test_read_only_apps_init_directory_falls_back_to_legacy_path(self):
        context = SimpleNamespace(
            IsCrealityOs=lambda: True,
            OsType=OsTypes.K1,
        )
        with tempfile.TemporaryDirectory() as legacyDir:
            with patch.object(Paths, "CrealityOsServiceFilePath_Apps", "/mock/apps-init"), \
                 patch.object(Paths, "CrealityOsServiceFilePath", legacyDir), \
                 patch("py_installer.Paths.os.path.isdir", return_value=True), \
                 patch("py_installer.Paths.tempfile.mkstemp", side_effect=PermissionError("read-only")):
                self.assertEqual(legacyDir, Paths.GetServiceFileFolderPath(context))

    def test_k1_migration_stages_on_destination_filesystem_and_keeps_old_file_until_start(self):
        try:
            oldDir = tempfile.TemporaryDirectory(dir="/tmp")
            newDir = tempfile.TemporaryDirectory(dir="/dev/shm")
        except OSError as e:
            self.skipTest("Separate /tmp and /dev/shm filesystems are unavailable: " + str(e))
        self.addCleanup(oldDir.cleanup)
        self.addCleanup(newDir.cleanup)
        if os.stat(oldDir.name).st_dev == os.stat(newDir.name).st_dev:
            self.skipTest("/tmp and /dev/shm are not separate filesystems")

        oldPath = os.path.join(oldDir.name, "S66octoeverywhere_service")
        newPath = os.path.join(newDir.name, "S66octoeverywhere_service")
        with open(oldPath, "w", encoding="utf-8") as serviceFile:
            serviceFile.write("#!/bin/sh\necho service\n")
        os.chmod(oldPath, 0o644)

        realReplace = os.replace

        def verify_replace_is_destination_local(source, destination):
            self.assertNotEqual(os.stat(oldPath).st_dev, os.stat(source).st_dev)
            self.assertEqual(os.stat(source).st_dev, os.stat(os.path.dirname(destination)).st_dev)
            return realReplace(source, destination)

        def verify_new_service_starts(path, throwOnBadReturnCode=True):
            self.assertEqual(newPath, path)
            self.assertTrue(os.path.isfile(oldPath))
            self.assertTrue(os.path.isfile(newPath))
            self.assertTrue(os.access(newPath, os.X_OK))

        with patch("py_installer.Updater.os.replace", side_effect=verify_replace_is_destination_local), \
             patch.object(Service, "RestartK1Service", side_effect=verify_new_service_starts):
            result = Updater._MigrateK1ServiceFile(oldPath, newPath)

        self.assertEqual(newPath, result)
        self.assertFalse(os.path.exists(oldPath))
        self.assertTrue(os.path.isfile(newPath))

    def test_failed_migration_restarts_original_service_and_keeps_its_file(self):
        with tempfile.TemporaryDirectory() as tempDir:
            oldDir = os.path.join(tempDir, "old")
            newDir = os.path.join(tempDir, "new")
            os.mkdir(oldDir)
            os.mkdir(newDir)
            oldPath = os.path.join(oldDir, "S66octoeverywhere_service")
            newPath = os.path.join(newDir, "S66octoeverywhere_service")
            with open(oldPath, "w", encoding="utf-8") as serviceFile:
                serviceFile.write("#!/bin/sh\necho service\n")

            def restart(path, throwOnBadReturnCode=True):
                if path == newPath:
                    raise RuntimeError("new service failed")
                self.assertEqual(oldPath, path)
                self.assertTrue(os.path.isfile(oldPath))
                self.assertFalse(os.path.exists(newPath))

            with patch.object(Service, "RestartK1Service", side_effect=restart) as restartService:
                with self.assertRaisesRegex(RuntimeError, "new service failed"):
                    Updater._MigrateK1ServiceFile(oldPath, newPath)

            self.assertEqual([call(newPath, True), call(oldPath, True)], restartService.call_args_list)
            self.assertTrue(os.path.isfile(oldPath))
            self.assertFalse(os.path.exists(newPath))

    def test_debian_case_distinct_units_are_both_restarted(self):
        with tempfile.TemporaryDirectory() as serviceDir:
            upperName = "octoeverywhere-Printer.service"
            lowerName = "octoeverywhere-printer.service"
            for name in (upperName, lowerName):
                with open(os.path.join(serviceDir, name), "w", encoding="utf-8"):
                    pass

            context = SimpleNamespace(
                OsType=OsTypes.Debian,
                RepoRootFolder="/mock/repo",
            )
            with patch.object(Paths, "GetServiceFileFolderPaths", return_value=[serviceDir]), \
                 patch.object(OptionalDepsInstaller, "TryToInstallDepsAsync"), \
                 patch.object(OptionalDepsInstaller, "WaitForInstallToComplete"), \
                 patch.object(Util, "RunShellCommand", return_value=(0, "", "")), \
                 patch("py_installer.Updater.Service.RestartDebianService") as restart, \
                 patch("py_installer.Updater.Version.GetPluginVersion", return_value="test-version"), \
                 patch.object(Updater, "EnsureCronUpdateJob"):
                Updater().DoUpdate(context)

            self.assertEqual(
                [call(upperName, False), call(lowerName, False)],
                restart.call_args_list)


if __name__ == "__main__":
    unittest.main()
