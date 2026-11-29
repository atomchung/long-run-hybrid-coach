import Toybox.Application;
import Toybox.Lang;
import Toybox.Test;

(:test)
function theProbeShowsTheSettingAndTheBackgroundRuns(logger) {
    Application.Properties.setValue("pairingCode", "");
    Test.assert(probeLines() == null);
    Application.Properties.setValue("pairingCode", "TEST1234");
    Application.Storage.deleteValue("probeRuns");
    Application.Storage.deleteValue("probeInstall");
    var lines = probeLines();
    Test.assert(lines[0].equals("set TEST1234") && lines[1].equals("bg 0"));
    Application.Storage.setValue("probeRuns", 3);
    Application.Storage.setValue("probeLast", 1795920000);
    Application.Storage.setValue("probeSeen", "TEST1234");
    Application.Storage.setValue("probeInstall", 1795919000);
    lines = probeLines();
    logger.debug(lines[1]);
    Test.assert(lines[1].find("bg 3 ") == 0 && lines[1].find(" TEST1234 i") != null);
    Application.Properties.setValue("pairingCode", "");
    Application.Storage.deleteValue("probeRuns");
    Application.Storage.deleteValue("probeLast");
    Application.Storage.deleteValue("probeSeen");
    Application.Storage.deleteValue("probeInstall");
    return true;
}
