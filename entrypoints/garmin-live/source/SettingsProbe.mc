import Toybox.Application;
import Toybox.Background;
import Toybox.Lang;
import Toybox.System;
import Toybox.Time;
import Toybox.Time.Gregorian;

// A beta-only probe for pairing through the phone's settings. It answers what the Connect
// IQ docs leave open on a real watch: whether a data field's background service runs while
// Run is closed, whether a code typed into the Connect IQ app's settings reaches the watch
// then, and what the field reads when Run opens. It sends nothing anywhere.
(:background)
module SettingsProbe {
    function register() as Void {
        if (Background.getTemporalEventRegisteredTime() == null) {
            Background.registerForTemporalEvent(new Time.Duration(5 * 60));
        }
    }

    // The pairing code typed into the phone's settings, or null while there is none.
    function setting() {
        var value = null;
        try {
            value = Application.Properties.getValue("pairingCode");
        } catch (error) {
            value = null;
        }
        return (value instanceof Lang.String && value.length() > 0) ? value : null;
    }
}

(:background)
class SettingsProbeService extends System.ServiceDelegate {
    function initialize() {
        ServiceDelegate.initialize();
    }

    function onTemporalEvent() as Void {
        var runs = Application.Storage.getValue("probeRuns");
        runs = (runs instanceof Lang.Number) ? runs + 1 : 1;
        var seen = SettingsProbe.setting();
        Application.Storage.setValue("probeRuns", runs);
        Application.Storage.setValue("probeLast", Time.now().value());
        Application.Storage.setValue("probeSeen", (seen == null) ? "-" : seen);
        Background.exit(null);
    }
}

function probeClock(seconds) {
    if (!(seconds instanceof Lang.Number)) {
        return "--:--";
    }
    var info = Gregorian.info(new Time.Moment(seconds), Time.FORMAT_SHORT);
    return info.hour.format("%02d") + ":" + info.min.format("%02d");
}

// Two lines for the row of zeros while a code sits in the settings, or null: the code the
// field reads now, then how often the background ran, when it last ran and what it saw,
// and when the install ran in the background.
function probeLines() {
    var code = SettingsProbe.setting();
    if (code == null) {
        return null;
    }
    var runs = Application.Storage.getValue("probeRuns");
    var second = "bg " + ((runs instanceof Lang.Number) ? runs.format("%d") : "0");
    if (runs instanceof Lang.Number) {
        second += " " + probeClock(Application.Storage.getValue("probeLast"))
            + " " + Application.Storage.getValue("probeSeen");
    }
    var installed = Application.Storage.getValue("probeInstall");
    if (installed != null) {
        second += " i" + probeClock(installed);
    }
    return ["set " + code, second];
}
