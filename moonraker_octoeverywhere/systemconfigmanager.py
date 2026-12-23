import os
import re
import subprocess
import logging
from typing import Set

from octoeverywhere.ostypeidentifier import OsTypeIdentifier
from octoeverywhere.Proto.OsType import OsType

class SystemConfigManager:

    # This can't change or it will break old installs.
    c_updateConfigFileName = "octoeverywhere-system.cfg"
    c_moonrakerConfigFileName = "moonraker.conf"

    # We use config files to integrate into moonraker's update manager, which allows our plugin repo to stay updated.
    # This also write a block that's used to allow the announcement system to show updates from our repo.
    # This function ensures they exist and are up to date. If not, they are fixed.
    @staticmethod
    def EnsureUpdateManagerFilesSetup(logger:logging.Logger, klipperConfigDir:str, serviceName:str, pyVirtEnvRoot:str, repoRoot:str, disableMoonrakerConfigFileWrites:bool):

        # Keep this check next to the code that performs the write so future callers
        # can't accidentally bypass the startup-level setting.
        if disableMoonrakerConfigFileWrites:
            logger.info("Moonraker config file writes are disabled, skipping update manager file setup.")
            return

        # Special case for K1 and K1 max setups. If the service file name is the special init.d name, we can just use
        # the started "octoeverywhere" and the update manager will find the right service to manage.
        # This was tested, and both the UI to control services and the update manager worked with this setup.
        if serviceName.startswith("S66"):
            serviceName = "octoeverywhere"

        # Some setups, (it seems mostly like on the K1 and K1 max) don't fully setup the virtual env, but it's setup enough things work.
        # However the Moonraker update manager checks for ./bin/activate to be there and it must be a file. Luckily it doesn't use the activate script, it only uses
        # the python and pip executables. So we can make an dummy file to make Moonraker happy.
        try:
            activateFilePath = os.path.join(pyVirtEnvRoot, "bin", "activate")
            if os.path.exists(activateFilePath) is False:
                logger.warning("No virtual env active script was found, we are creating a dummy file.")
                with open(activateFilePath, "w", encoding="utf-8") as file:
                    file.write("echo 'This is a dummy file created by the OctoEverywhere plugin to make Moonraker happy.'")
        except Exception as e:
            logger.error("Failed to create the virtual env dummy activate file. "+str(e))

        # Moonraker installs Python dependencies directly. Match install.sh so Sonic Pad updates
        # keep the urllib3 version compatible with the device's older OpenSSL.
        isSonicPad = OsTypeIdentifier.DetectOsType() == OsType.CrealitySonicPad

        # Create the expected update config contents
        # Note that the update_manager extension name and the managed_services names must match, and the must match the systemd service file name.
        #
        # Note about deprecated options. We have the new option but it's commented out, because if we include both the new and old options moonraker warns about unparsed vars (the old options)
        # So for now, we use the old ones, until moonraker drops support for them and we have to move. The problem is then the plugin will not work on older installs after that.
        d = {
            'RepoRootFolder': repoRoot,
            'ServiceName' : serviceName,
            'pyVirtEnvRoot' : pyVirtEnvRoot,
            'RequirementsFile': "requirements-sonicpad.txt" if isSonicPad else "requirements.txt",
        }
        expectedUpdateFileContent = '''\
[update_manager {ServiceName}]
type: git_repo
# Using `channel: beta` makes moonraker only update to the lasted tagged commit on the branch. Which lets us control releases.
channel: beta
path: {RepoRootFolder}
origin: https://github.com/QuinnDamerell/OctoPrint-OctoEverywhere.git
# env is deprecated for virtualenv, but for now we can only use one and must use the older option for compat.
env: {pyVirtEnvRoot}/bin/python
#virtualenv: {pyVirtEnvRoot}
# requirements is deprecated for system_dependencies, but for now we can only use one and must use the older option for compat.
requirements: {RequirementsFile}
# system_dependencies: moonraker-system-dependencies.json
install_script: install.sh
managed_services:
  {ServiceName}

# This allows users of OctoEverywhere to get announcements from the system.
[announcements]
subscriptions:
    octoeverywhere
'''.format(**d)

        # Create the expected file path of our update config.
        oeUpdateConfigFile = os.path.join(klipperConfigDir, SystemConfigManager.c_updateConfigFileName)

        # Ensure that the main moonraker config file has the include for our sub config file
        SystemConfigManager._ensureMoonrakerConfigHasUpdateConfigInclude(klipperConfigDir, logger)

        # See if there's an existing file, and if the file contents match this exactly.
        # If so, there's no need to update it.
        if os.path.exists(oeUpdateConfigFile):
            with open(oeUpdateConfigFile, "r", encoding="utf-8") as file:
                existingFileContents = file.read()
                if existingFileContents == expectedUpdateFileContent:
                    logger.info("Existing update config file found with the correct file contents.")
                    return

        # We need to create or update the file.
        with open(oeUpdateConfigFile, "w", encoding="utf-8") as file:
            file.write(expectedUpdateFileContent)
        logger.info("No update config found or it was out of date, writing a new file.")

        # Moonraker reads its update config on startup, so reload it only after a change.
        # Sonic Pad uses OpenWrt init scripts. The installer copies the Moonraker instance
        # suffix to the OctoEverywhere service name. Never restart another printer's instance.
        if isSonicPad:
            match = re.fullmatch(r"octoeverywhere_service(\.[0-9]+)?", serviceName)
            if match is None:
                logger.warning("Unknown Sonic Pad service %s, restart Moonraker to apply the update config.", serviceName)
                return
            restartCommand = ["/etc/init.d/moonraker_service" + (match.group(1) or ""), "restart"]
        else:
            restartCommand = ["systemctl", "restart", "moonraker"]
        logger.info("Restarting Moonraker to load the updated config.")
        try:
            subprocess.run(restartCommand, check=True)
        except Exception as e:
            logger.warning("Failed to restart moonraker service. "+str(e))


    # This doesn't relate to the update manager, but if we put our service name in this file
    # The user can then use the UI buttons to start, restart, and stop it.
    # Details: https://moonraker.readthedocs.io/en/latest/configuration/#allowed-services
    # TODO - Eventually we will get our PR in that will add this to moonraker's default list.
    @staticmethod
    def EnsureAllowedServicesFile(logger:logging.Logger, klipperConfigDir:str, serviceName:str) -> None:
        try:
            allowedServiceNames = [serviceName, f"{serviceName}_service"]
            # K1/K1 Max installs use an init.d file name like S66octoeverywhere_service,
            # but the update-manager config intentionally maps the managed service name
            # to "octoeverywhere". Add both so older Moonraker builds can restart the
            # service after updates.
            if serviceName.startswith("S66"):
                allowedServiceNames.append("octoeverywhere")

            # Make the expected file path, it should be one folder up from the config folder
            dataRootDir = os.path.abspath(os.path.join(klipperConfigDir, os.pardir))
            allowedServiceFile = os.path.join(dataRootDir, "moonraker.asvc")

            # Test if we have a file.
            if os.path.exists(allowedServiceFile) is False:
                # This isn't the end of the world, so don't worry about it
                logger.info("Failed to find moonraker allowed services file.")
                return

            # Check if we are already in the file.
            with open(allowedServiceFile, "r", encoding="utf-8") as file:
                lines = file.readlines()
                existingEntries:Set[str] = set()
                for line in lines:
                    entry = line.strip()
                    if len(entry) != 0:
                        existingEntries.add(entry)

                missingEntries = [name for name in allowedServiceNames if name not in existingEntries]
                if len(missingEntries) == 0:
                    logger.info("We found our name existing in the moonraker allowed service file, so there's nothing to do.")
                    return

            # Add our name.
            try:
                with open(allowedServiceFile,'a', encoding="utf-8") as f:
                    # The current format this doc is not have a trailing \n, so we need to add one.
                    # We also add a few other variants of the name used on different systems. According to the docs only
                    # The one name should be required, but that doesn't seem to be that case on all Moonraker installs.
                    for name in missingEntries:
                        f.write("\n"+name)
                    f.write("\n")
            except PermissionError as e:
                logger.warning("We tried to write the moonraker allowed services file but don't have permissions "+str(e))
                return
            logger.info("Our name wasn't found in moonraker's allowed service file, so we added it.")
        except Exception as e:
            logger.error("Exception throw in EnsureAllowedServicesFile, "+str(e))


    @staticmethod
    def _ensureMoonrakerConfigHasUpdateConfigInclude(klipperConfigDir:str, logger:logging.Logger):
        # Create the path where we should find the file, and make sure it exists. If not throw, so things blow up.
        moonrakerConfigFileName = SystemConfigManager.c_moonrakerConfigFileName
        moonrakerConfigFilePath = os.path.join(klipperConfigDir, moonrakerConfigFileName)
        if os.path.exists(moonrakerConfigFilePath) is False:
            raise Exception("Failed to find the "+moonrakerConfigFileName+" file in dir. Expected: "+moonrakerConfigFilePath)

        # Look for our include in the main moonraker config file.
        includeText = "[include "+SystemConfigManager.c_updateConfigFileName+"]"
        with open(moonrakerConfigFilePath, "r", encoding="utf-8") as file:
            lines = file.readlines()
            for line in lines:
                if includeText.lower() in line.lower():
                    logger.info("Our existing update config file include was found in the moonraker config.")
                    return

        # We should always have permissions, since the installer sets them, but if not, we'll just fail.
        try:
            # The text wasn't found, append it to the end of the config file.
            with open(moonrakerConfigFilePath, 'a', encoding="utf-8") as f:
                f.write("\n"+includeText+"\n")
        except PermissionError as e:
            logger.error("We tried to update the moonraker config to add our include, but we don't have file permissions. "+str(e))
            return
        logger.info("Our update config include was not found in the moonraker config, so we added it.")
