import os
import json
import base64
import shutil
import tempfile
from typing import Optional

from .Util import Util
from .Logging import Logger
from .Context import Context, ElegooPrinterProtocols
from .Context import OsTypes
from .Paths import Paths


# Responsible for creating, running, and ensuring the service is installed and running.
class Service:

    def Install(self, context:Context) -> None:
        Logger.Header("Setting Up OctoEverywhere's System Service...")

        # We always re-write the service file, to make sure it's current.
        if os.path.exists(context.ServiceFilePath):
            Logger.Debug("Service file already exists, recreating.")

        # Create the service file.

        # First, we create a json object that we use as arguments. Using a json object makes parsing and such more flexible.
        # We base64 encode the json string to prevent any arg passing issues with things like quotes, spaces, or other chars.
        # Note some of these vars might be null, in the companion Setup case
        args = {
            'ConfigFolder': context.ConfigFolder,
            'LogFolder': context.LogsFolder,
            'LocalFileStoragePath': context.LocalFileStorageFolder,
            'ServiceName': context.ServiceName,
            'VirtualEnvPath': context.VirtualEnvPath,
            'RepoRootFolder': context.RepoRootFolder,
            'IsCompanion' : context.IsCompanionSetup,
        }
        # Set plugin specific vars.
        # These vars are used on all companion and bambu setups.
        if context.IsCompanionBambuOrElegoo():
            args['CompanionInstanceIdStr'] = context.CompanionInstanceId
        # These vars are used on anything that's NOT a companion or bambu
        if not context.IsCompanionBambuOrElegoo():
            args['MoonrakerConfigFile'] = context.MoonrakerConfigFilePath

        # We have to convert to bytes -> encode -> back to string.
        argsJson = json.dumps(args)
        argsJsonBase64 = base64.urlsafe_b64encode(bytes(argsJson, "utf-8")).decode("utf-8")

        # Get the correct module host for the service to run, based on the install type.
        moduleNameToRun = "moonraker_octoeverywhere"
        if context.IsBambuSetup:
            moduleNameToRun = "bambu_octoeverywhere"
        elif context.IsElegooSetup:
            if context.ElegooPrinterProtocol == ElegooPrinterProtocols.Cc2:
                moduleNameToRun = "elegoo_cc2_octoeverywhere"
            else:
                moduleNameToRun = "elegoo_octoeverywhere"
        elif context.IsPrusaLinkSetup:
            moduleNameToRun = "prusalink_octoeverywhere"

        # Base on the OS type, install the service differently
        if context.OsType == OsTypes.Debian:
            self._InstallDebian(context, argsJsonBase64, moduleNameToRun)
        elif context.OsType == OsTypes.SonicPad or context.OsType == OsTypes.K2:
            self._InstallSonicPadAndK2(context, argsJsonBase64, moduleNameToRun)
        elif context.OsType == OsTypes.K1:
            self._InstallK1(context, argsJsonBase64, moduleNameToRun)
        else:
            raise Exception("Service install is not supported for this OS type yet. Contact support!")


    # Install for debian setups
    def _InstallDebian(self, context:Context, argsJsonBase64:str, moduleNameToRun:str) -> None:
        serviceName = "Moonraker"
        optionalAfter = "moonraker.service"
        if context.IsBambuSetup:
            serviceName = "Bambu Lab Printers"
            optionalAfter = ""
        if context.IsElegooSetup:
            serviceName = "Elegoo Printers"
            optionalAfter = ""
        if context.IsPrusaLinkSetup:
            serviceName = "Prusa Link"
            optionalAfter = ""
        s = f'''\
    # OctoEverywhere For {serviceName}
    [Unit]
    Description=OctoEverywhere For {serviceName}
    # Start after network.
    After=network-online.target {optionalAfter}

    [Install]
    WantedBy=multi-user.target

    # Simple service, targeting the user that was used to install the service, simply running our py host script.
    [Service]
    Type=simple
    User={context.UserName}
    WorkingDirectory={context.RepoRootFolder}
    # We added these to try to control PY's memory usage on low memory systems.
    Environment="MALLOC_TRIM_THRESHOLD_=65536"
    Environment="MALLOC_ARENA_MAX=2"
    ExecStart={context.VirtualEnvPath}/bin/python3 -m {moduleNameToRun} "{argsJsonBase64}"
    Restart=always
    # Since we will only restart on a fatal Logger.Error, set the restart time to be a bit higher, so we don't spin and spam.
    RestartSec=10
'''
        if context.SkipSudoActions:
            Logger.Warn("Skipping service file creation, registration, and starting due to skip sudo actions flag.")
            return

        Logger.Debug("Service config file contents to write: "+s)
        Logger.Debug("Creating service file "+context.ServiceFilePath+"...")
        with open(context.ServiceFilePath, "w", encoding="utf-8") as serviceFile:
            serviceFile.write(s)

        Logger.Debug("Registering service...")
        Util.RunShellCommand("systemctl enable "+context.ServiceName)
        Util.RunShellCommand("systemctl daemon-reload")

        # Stop and start to restart any running services.
        Logger.Debug("Starting service...")
        Service.RestartDebianService(context.ServiceName)

        Logger.Info("Service setup and start complete!")


    # Install for sonic pad setups.
    def _InstallSonicPadAndK2(self, context:Context, argsJsonBase64:str, moduleNameToRun:str) -> None:
        # First, write the service file
        # Notes:
        #   Set start to be 66, so we start after Moonraker.
        #   OOM_ADJ=-17 prevents us from being killed in an OOM
        startNumberStr = "66"
        # On the sonic pad it's "moonraker_service" and on the K2 it's "moonraker"
        depend = "moonraker_service" if context.OsType == OsTypes.SonicPad else "moonraker"
        s = f'''\
#!/bin/sh /etc/rc.common
# Copyright (C) 2006-2011 OpenWrt.org

START={startNumberStr}
STOP=1
DEPEND={depend}
USE_PROCD=1
OOM_ADJ=-17

start_service() {{
    procd_open_instance
    # procd_set_param replaces an existing parameter. Keep all environment
    # variables in one call so later values don't discard PYTHONPATH.
    procd_set_param env HOME=/root PYTHONPATH={context.RepoRootFolder} MALLOC_TRIM_THRESHOLD_=65536 MALLOC_ARENA_MAX=2
    procd_set_param oom_adj $OOM_ADJ
    procd_set_param command {context.VirtualEnvPath}/bin/python3 -m {moduleNameToRun} "{argsJsonBase64}"
    procd_close_instance
}}
'''
        if context.SkipSudoActions:
            Logger.Warn("Skipping service file creation, registration, and starting due to skip sudo actions flag.")
            return

        Logger.Debug("Service config file contents to write: "+s)
        Logger.Debug("Creating service file "+context.ServiceFilePath+"...")
        with open(context.ServiceFilePath, "w", encoding="utf-8") as serviceFile:
            serviceFile.write(s)

        # Make the script executable.
        Logger.Debug("Making the service executable...")
        Util.RunShellCommand(f"chmod +x {context.ServiceFilePath}")

        Logger.Debug("Starting the service...")
        Service.RestartSonicPadService(context.ServiceFilePath)

        Logger.Info("Service setup and start complete!")


    # Install for k1 and k1 max
    def _InstallK1(self, context:Context, argsJsonBase64:str, moduleNameToRun:str)  -> None:
        # On the K1 start-stop-daemon is used to run services.
        # But, to launch our service, we have to use the py module run, which requires a environment var to be
        # set for PYTHONPATH. The command can't set the env, so we write this script to our store, where we then run
        # the service from.
        runScriptFilePath = os.path.join(context.LocalFileStorageFolder, "run-octoeverywhere-service.sh")
        runScriptContents = f'''\
#!/bin/sh
#
# Runs OctoEverywhere service on the K1 and K1 max.
# The start-stop-daemon can't handle setting env vars, but the python module run command needs PYTHONPATH to be set
# to find the module correctly. Thus we point the service to this script, which sets the env and runs py.
#
# Don't edit this script, it's generated by the ./install.sh script during the OE install and update..
#
PYTHONPATH={context.RepoRootFolder} {context.VirtualEnvPath}/bin/python3 -m {moduleNameToRun} "{argsJsonBase64}"
exit $?
'''
        # Write the required service file, make it point to our run script.
        serviceFileContents = '''\
#!/bin/sh
#
# Starts OctoEverywhere service.
#

PID_FILE=/var/run/octoeverywhere.pid

start() {
    # We added these to try to control PY's memory usage on low memory systems.
    export MALLOC_TRIM_THRESHOLD_=65536
    export MALLOC_ARENA_MAX=2
    HOME=/root start-stop-daemon -S -q -b -m -p $PID_FILE --exec '''+runScriptFilePath+'''
}
stop() {
        start-stop-daemon -K -q -p $PID_FILE
}
restart() {
        stop
        sleep 1
        start
}

case "$1" in
  start)
        start
        ;;
  stop)
        stop
        ;;
  restart|reload)
        restart
        ;;
  *)
        echo "Usage: $0 {start|stop|restart}"
        exit 1
esac

exit $?
}}
'''
        if context.SkipSudoActions:
            Logger.Warn("Skipping service file creation, registration, and starting due to skip sudo actions flag.")
            return

        # Write the run script
        Logger.Debug("Run script file contents to write: "+runScriptContents)
        Logger.Debug("Creating service run script...")
        with open(runScriptFilePath, "w", encoding="utf-8") as runScript:
            runScript.write(runScriptContents)

        # Make the script executable.
        Logger.Debug("Making the run script executable...")
        Util.RunShellCommand(f"chmod +x {runScriptFilePath}")

        context.ServiceFilePath = Service.InstallOrUpdateK1Service(context.ServiceFilePath, serviceFileContents)
        Logger.Info("Service setup and start complete!")


    # On newer K1s, files we put in /etc/init.d can disappear on reboot. Move existing
    # installs to the apps folder when the user runs either the installer or the updater.
    @staticmethod
    def InstallOrUpdateK1Service(serviceFilePath:str, serviceFileContents:Optional[str]=None) -> str:
        serviceName = os.path.basename(serviceFilePath)
        oldServiceFilePath = os.path.join(Paths.CrealityOsServiceFilePath, serviceName)
        appsServiceFilePath = os.path.join(Paths.CrealityOsServiceFilePath_K1Apps, serviceName)

        # If the apps folder is now read only, keep using the existing service there.
        # The args and paths we change on reinstall are in the separate run script.
        if serviceFilePath == oldServiceFilePath and os.path.isfile(appsServiceFilePath):
            Service.RestartK1Service(appsServiceFilePath)
            return appsServiceFilePath

        serviceExists = os.path.isfile(serviceFilePath)
        hasOldService = serviceFilePath != oldServiceFilePath and os.path.isfile(oldServiceFilePath)
        if hasOldService and serviceExists and os.path.samefile(serviceFilePath, oldServiceFilePath):
            hasOldService = False

        # These folders can be on different file systems. Create the new script in the
        # destination folder and make sure it's executable before we stop anything.
        if serviceFileContents is not None or (hasOldService and serviceExists is False):
            with tempfile.TemporaryDirectory(dir=os.path.dirname(serviceFilePath)) as tempFolder:
                tempFilePath = os.path.join(tempFolder, serviceName)
                if serviceFileContents is None:
                    # On an update we can use the existing script as is.
                    Logger.Info(f"Moving the OctoEverywhere service to {serviceFilePath}")
                    shutil.copyfile(oldServiceFilePath, tempFilePath)
                else:
                    with open(tempFilePath, "w", encoding="utf-8") as serviceFile:
                        serviceFile.write(serviceFileContents)
                os.chmod(tempFilePath, 0o755)
                if os.access(tempFilePath, os.X_OK) is False:
                    raise Exception(f"Can't run the K1 service from {serviceFilePath}.")
                os.replace(tempFilePath, serviceFilePath)
        elif serviceExists is False:
            raise Exception(f"Failed to find the K1 service file {serviceFilePath}.")

        try:
            Service.RestartK1Service(serviceFilePath)
        except Exception:
            if hasOldService:
                Logger.Warn("Failed to start the new K1 service. Restarting the old service.")
                try:
                    if serviceExists is False:
                        os.remove(serviceFilePath)
                finally:
                    Service.RestartK1Service(oldServiceFilePath)
            raise

        # Only remove the old script after we know the new one started.
        if hasOldService:
            try:
                os.remove(oldServiceFilePath)
            except OSError as e:
                Logger.Warn(f"Failed to remove the old K1 service file {oldServiceFilePath}. {e}")
        return serviceFilePath


    @staticmethod
    def RestartK1Service(serviceFilePath:str, throwOnBadReturnCode = True)  -> None:
        # These some times fail depending on the state of the service, which is fine.
        Util.RunShellCommand(f"{serviceFilePath} stop", False)

        # Using this start-stop-daemon system, if we issue too many start, stop, restarts in quickly, the PID file gets out of
        # sync and multiple process can spawn. That's bad because the websockets will disconnect each other.
        # So we will run this run command to ensure that all of the process are dead, before we start a new one.
        Util.RunShellCommand("ps -ef | grep 'moonraker_octoeverywhere' | grep -v grep | awk '{print $1}' | xargs -r kill -9", throwOnBadReturnCode)
        Util.RunShellCommand(f"{serviceFilePath} start", throwOnBadReturnCode)


    @staticmethod
    def RestartSonicPadService(serviceFilePath:str, throwOnBadReturnCode = True)  -> None:
        # These some times fail depending on the state of the service, which is fine.
        Util.RunShellCommand(f"{serviceFilePath} stop", False)
        Util.RunShellCommand(f"{serviceFilePath} reload", False)
        Util.RunShellCommand(f"{serviceFilePath} enable" , False)
        Util.RunShellCommand(f"{serviceFilePath} start", throwOnBadReturnCode)


    @staticmethod
    def RestartDebianService(serviceName:str, throwOnBadReturnCode = True)  -> None:
        (returnCode, output, errorOut) = Util.RunShellCommand("systemctl stop "+serviceName, throwOnBadReturnCode)
        if returnCode != 0:
            Logger.Warn(f"Service {serviceName} might have failed to stop. Output: {output} Error: {errorOut}")
        (returnCode, output, errorOut) = Util.RunShellCommand("systemctl start "+serviceName, throwOnBadReturnCode)
        if returnCode != 0:
            Logger.Warn(f"Service {serviceName} might have failed to start. Output: {output} Error: {errorOut}")
