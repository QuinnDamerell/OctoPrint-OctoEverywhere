import logging
import unittest
from unittest.mock import Mock, patch

from tests.test_dependency_stubs import InstallTestDependencyStubs

InstallTestDependencyStubs()

# pylint: disable=wrong-import-position
from moonraker_octoeverywhere.jsonrpcresponse import JsonRpcResponse  # noqa: E402
from moonraker_octoeverywhere.lightmanager import LightManager, MoonrakerClient  # noqa: E402


class TestMoonrakerLights(unittest.TestCase):
    def setUp(self) -> None:
        self.Client = Mock()
        self.Client.SendJsonRpcRequest.return_value = JsonRpcResponse.FromSuccess({"devices": []})
        patcher = patch.object(MoonrakerClient, "Get", return_value=self.Client)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.Lights = LightManager(logging.getLogger("TestMoonrakerLights"))


    def test_chamber_led_reports_pwm_status_and_preserves_pin_case_for_controls(self) -> None:
        self.Client.GetPrinterObjectList.return_value = ["output_pin Chamber_LED"]
        self.assertEqual(self.Lights.GetLightObjectNames(), {"output_pin Chamber_LED": None})
        for value, isOn in ((0.0, False), (0.2, True), (1.0, True)):
            status = self.Lights.GetLightStatus({"output_pin Chamber_LED": {"value": value}})
            self.assertEqual([(light.Name, light.IsOn) for light in status or []], [("Chamber_LED", isOn)])

        self.Client.SendJsonRpcRequest.return_value = JsonRpcResponse.FromSimpleSuccess("ok")
        for on, value in ((True, "1.0"), (False, "0.0")):
            self.assertTrue(self.Lights.SetLightState("Chamber_LED", on))
            self.Client.SendJsonRpcRequest.assert_called_with("printer.gcode.script", {
                "script": f"SET_PIN PIN=Chamber_LED VALUE={value}",
            })


    def test_klipper_led_alias_keeps_existing_light_names_and_supported_types(self) -> None:
        objects = ["led chamber_led", "output_pin cavity_led", "neopixel case_light", "dotstar toolhead_lights"]
        self.Client.GetPrinterObjectList.return_value = objects
        self.assertEqual(self.Lights.GetLightObjectNames(), dict.fromkeys(objects))


    def test_chamber_led_and_power_device_can_report_status_together(self) -> None:
        self.Client.GetPrinterObjectList.return_value = ["output_pin chamber_led"]
        self.Client.SendJsonRpcRequest.return_value = JsonRpcResponse.FromSuccess({
            "devices": [{"device": "desk_light", "status": "off"}],
        })
        status = self.Lights.GetLightStatus({"output_pin chamber_led": {"value": 1}})
        self.assertEqual({light.Name: light.IsOn for light in status or []}, {"chamber_led": True, "desk_light": False})


    def test_chamber_led_requires_exact_klipper_name_and_does_not_match_power_devices(self) -> None:
        self.Client.GetPrinterObjectList.return_value = [
            "output_pin chamber_led_aux", "led status_chamber_led", "neopixel status_led",
            "multi_pin chamber_led_pins", "fan_generic chamber_led",
        ]
        self.Client.SendJsonRpcRequest.return_value = JsonRpcResponse.FromSuccess({
            "devices": [{"device": "chamber_led", "status": "on"}],
        })
        self.assertFalse(self.Lights.HasLights())
        self.assertEqual(self.Lights.GetLightObjectNames(), {})


if __name__ == "__main__":
    unittest.main()
