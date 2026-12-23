import os
import tempfile

# A simple holder of commonly used paths.
class Paths:

    # The systemd path where we expect to find moonraker service files AND where we will put our service file.
    SystemdServiceFilePath = "/etc/systemd/system"

    # For the Creality OS, the service path is different.
    # The OS is based on WRT, so it's not Debian.
    CrealityOsServiceFilePath = "/etc/init.d"

    # On newer K1 printers, this is the init folder that survives a reboot.
    CrealityOsServiceFilePath_K1Apps = "/usr/apps/etc/init.d"

    # For the Sonic Pad, this is the path we know we will find the printer configs and printer log locations.
    # The printer data will not be standard setup, so it will be like <root folder>/printer_config, <root folder>/printer_logs
    CrealityOsUserDataPath_SonicPad = "/mnt/UDISK"

    # For the K1/K1Max, this is the path we know we will find the printer configs and printer log locations.
    # They will be the standard Klipper setup, such as printer_data/config, printer_data/logs, etc.
    CrealityOsUserDataPath_K1 = "/usr/data"

    # For the K2, this is the path we know we will find the printer configs and printer log locations.
    # They will be the standard Klipper setup, such as printer_data/config, printer_data/logs, etc.
    CrealityOsUserDataPath_K2 = "/mnt/UDISK"

    # On some K1s the apps folder exists, but it's on a read only file system.
    # Since we run as root, try creating a file there to make sure we can actually use it.
    @staticmethod
    def CanWriteServiceFile(folder:str) -> bool:
        try:
            with tempfile.NamedTemporaryFile(dir=folder):
                return True
        except OSError:
            return False


    @staticmethod
    def GetK1ServiceFilePath(serviceName:str) -> str:
        if os.path.isdir(Paths.CrealityOsServiceFilePath_K1Apps) and Paths.CanWriteServiceFile(Paths.CrealityOsServiceFilePath_K1Apps):
            return os.path.join(Paths.CrealityOsServiceFilePath_K1Apps, serviceName)
        return os.path.join(Paths.CrealityOsServiceFilePath, serviceName)
