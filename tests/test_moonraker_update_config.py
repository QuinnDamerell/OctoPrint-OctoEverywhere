import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from moonraker_octoeverywhere.systemconfigmanager import SystemConfigManager
from octoeverywhere.ostypeidentifier import OsTypeIdentifier
from octoeverywhere.Proto.OsType import OsType


class TestMoonrakerUpdateConfig(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "moonraker.conf").touch()
        (self.root / "bin").mkdir()
        (self.root / "bin" / "activate").touch()
        restart = patch("moonraker_octoeverywhere.systemconfigmanager.subprocess.run")
        self.restart = restart.start()
        self.addCleanup(restart.stop)

    def _GenerateConfig(self, osType:int, serviceName:str="octoeverywhere") -> str:
        with patch.object(OsTypeIdentifier, "DetectOsType", return_value=osType):
            SystemConfigManager.EnsureUpdateManagerFilesSetup(
                logging.getLogger(__name__), str(self.root), serviceName, str(self.root), str(self.root), False)
        return (self.root / SystemConfigManager.c_updateConfigFileName).read_text(encoding="utf-8")

    def test_only_sonic_pad_uses_its_own_requirements(self) -> None:
        for osType in (OsType.Debian, OsType.CrealityK1, OsType.CrealityK2):
            with self.subTest(osType=osType):
                self.assertIn("requirements: requirements.txt", self._GenerateConfig(osType).splitlines())
        self.restart.assert_called_once_with(["systemctl", "restart", "moonraker"], check=True)

    def test_sonic_pad_repairs_existing_update_config_once(self) -> None:
        # Older Sonic Pad installs have the same update config as Debian.
        serviceName = "octoeverywhere_service"
        previous = self._GenerateConfig(OsType.Debian, serviceName)
        self.restart.reset_mock()
        updated = self._GenerateConfig(OsType.CrealitySonicPad, serviceName)
        self.assertIn("requirements: requirements-sonicpad.txt", updated.splitlines())
        self.assertEqual(updated, previous.replace("requirements.txt", "requirements-sonicpad.txt"))
        self.assertEqual(self._GenerateConfig(OsType.CrealitySonicPad, serviceName), updated)
        self.restart.assert_called_once_with(["/etc/init.d/moonraker_service", "restart"], check=True)

    def test_sonic_pad_restarts_only_the_matching_instance(self) -> None:
        self._GenerateConfig(OsType.CrealitySonicPad, "octoeverywhere_service.2")
        self.restart.assert_called_once_with(["/etc/init.d/moonraker_service.2", "restart"], check=True)

    def test_unknown_sonic_pad_instance_still_gets_config_without_a_restart(self) -> None:
        updated = self._GenerateConfig(OsType.CrealitySonicPad, "octoeverywhere_service.custom")
        self.assertIn("requirements: requirements-sonicpad.txt", updated.splitlines())
        self.restart.assert_not_called()
