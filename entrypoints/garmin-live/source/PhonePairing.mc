import Toybox.Application;
import Toybox.Background;
import Toybox.Communications;
import Toybox.Lang;
import Toybox.System;
import Toybox.Time;

// Pairs this field from its settings on the phone: the athlete asks Coach for a code in the
// conversation and pastes it into "Pairing code" in the Connect IQ app, and the field's
// background service redeems it for the same device credential the code on the watch
// (Pairing) ends in, stored under the same keys.
//
// A setting that arrives while Run is closed wakes nothing, so the service looks on a
// timer, and only while it is worth it: every 5 minutes for the first hour after the field
// is installed or updated or a new code is seen, then every 30 minutes until a week after
// that. Opening Run unpaired or with a fresh pasted code adds an hour of 5-minute looks. A value that cannot be a code is never sent, and a code the server
// answered is not sent again.
(:background)
module PhonePairing {
    const REDEEM_PATH = "/v1/watch/pairings/redeem";
    const ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ";
    const FAST = 300;
    const SLOW = 1800;
    const FAST_FOR = 3600;
    const LOOK_FOR = 604800;

    // The code in the settings as the server spells it, or null when there is nothing there
    // that can be a code: eight characters of the code alphabet, ignoring case, spaces and
    // hyphens.
    function setting() {
        var value = null;
        try {
            value = Application.Properties.getValue("pairingCode");
        } catch (error) {
            value = null;
        }
        return normalize(value);
    }

    function normalize(value) {
        if (!(value instanceof Lang.String) || value.length() > 32) {
            return null;
        }
        var input = value.toUpper().toCharArray();
        var grouped = "";
        for (var n = 0; n < input.size(); n += 1) {
            var c = input[n].toString();
            if (!c.equals(" ") && !c.equals("\t")) { grouped += c; }
        }
        var plugin = grouped.find("P-") == 0;
        var chars = (plugin ? grouped.substring(2, grouped.length()) : grouped).toCharArray();
        var code = "";
        for (var i = 0; i < chars.size(); i += 1) {
            var ch = chars[i].toString();
            if (ch.equals("-")) {
                continue;
            }
            if (ALPHABET.find(ch) == null) {
                return null;
            }
            code += ch;
        }
        // The phone's alphanumeric editor may strip the separator. Nine symbols
        // cannot be a full Coach code, even when a full code starts with P.
        if (!plugin && code.length() == 9 && code.find("P") == 0) {
            return "P-" + code.substring(1, 9);
        }
        return code.length() == 8 ? (plugin ? "P-" + code : code) : null;
    }

    function paired() {
        return WatchBinding.read() != null;
    }

    // The code to redeem now, or null: one in the settings that the server has not
    // answered. A new code explicitly requests a replacement pairing.
    function waiting() {
        var code = setting();
        if (code == null || originFor(code).length() == 0 || code.equals(Application.Storage.getValue("phoneTried"))) {
            return null;
        }
        return code;
    }

    function adoptLegacy() as Void {
        if (Application.Storage.getValue(WatchBinding.KEY) != null || !paired()) { return; }
        // The old build ignored any paste while paired. Updating is not a request to switch.
        var oldSetting = setting();
        if (oldSetting != null) { Application.Storage.setValue("phoneTried", oldSetting); }
        Application.Storage.deleteValue("phoneSeenCode");
        Application.Storage.deleteValue("phoneResult");
        WatchBinding.save(WatchBinding.read());
    }

    // Install, update or a new code: an hour of quick looks, then slow ones for a week.
    function arm(now) as Void {
        Application.Storage.setValue("phoneArmed", now);
    }

    // Run opened unpaired: an hour of quick looks, without extending the week.
    function armQuick(now) as Void {
        Application.Storage.setValue("phoneQuick", now);
    }

    // Seconds between looks, or null for none.
    function every(isPaired, armedAt, quickAt, now) {
        if (isPaired) {
            return null;
        }
        var since = (armedAt instanceof Lang.Number) ? now - armedAt : 0;
        if (since < FAST_FOR || (quickAt instanceof Lang.Number && now - quickAt < FAST_FOR)) {
            return FAST;
        }
        return (since < LOOK_FOR) ? SLOW : null;
    }

    function schedule() as Void {
        scheduleAt(Time.now().value());
    }

    // Register, change or delete the timer to match every() at `now`. Re-registering the
    // same interval is skipped, so a look never postpones the next one.
    function scheduleAt(now) as Void {
        var want = every(paired() && waiting() == null, Application.Storage.getValue("phoneArmed"),
            Application.Storage.getValue("phoneQuick"), now);
        var have = Background.getTemporalEventRegisteredTime();
        if (want == null) {
            if (have != null) {
                Background.deleteTemporalEvent();
            }
            return;
        }
        if (!(have instanceof Time.Duration) || have.value() != want) {
            Background.registerForTemporalEvent(new Time.Duration(want));
        }
    }

    // A code seen for the first time: when, and a fresh hour of looking every 5 minutes.
    function noteSeen(code, now) as Void {
        if (code.equals(Application.Storage.getValue("phoneSeenCode"))) {
            return;
        }
        Application.Storage.setValue("phoneSeenCode", code);
        Application.Storage.setValue("phoneSeenAt", now);
        Application.Storage.deleteValue("phoneAt");
        Application.Storage.deleteValue("phoneResult");
        arm(now);
    }

    function originFor(code) {
        return code.find("P-") == 0 ? PLUGIN_SERVER : COACH_SERVER;
    }

    function lookupCode(code) {
        return code.find("P-") == 0 ? code.substring(2, code.length()) : code;
    }

    function redeem(code, callback) as Void {
        Communications.makeWebRequest(originFor(code) + REDEEM_PATH, {"code" => lookupCode(code)}, {
            :method => Communications.HTTP_REQUEST_METHOD_POST,
            :headers => {"Content-Type" => Communications.REQUEST_CONTENT_TYPE_JSON},
            :responseType => Communications.HTTP_RESPONSE_CONTENT_TYPE_JSON
        }, callback);
    }

    // What the server said about a code. Issued: the credential and the account label go
    // where a code shown on the watch puts them. Invalid: this code is not sent again.
    // Anything else (no phone, no connection, a 4xx or 5xx) is tried on the next look.
    // The time and the answer stay for the row of zeros to show.
    function record(code, status, data, now) as Void {
        if (!code.equals(setting()) || originFor(code).length() == 0) { return; }
        Application.Storage.setValue("phoneAt", now);
        if (status == 200 && data instanceof Lang.Dictionary) {
            var state = data["status"];
            var issued = data["credential"];
            if ("issued".equals(state) && issued instanceof Lang.String && issued.length() > 0) {
                WatchBinding.save(WatchBinding.make(originFor(code), issued, data["account_label"], now));
                Application.Storage.setValue("phoneTried", code);
                Application.Storage.setValue("phoneResult", "ok");
                return;
            }
            if ("invalid".equals(state)) {
                Application.Storage.setValue("phoneTried", code);
                Application.Storage.setValue("phoneResult", "no");
                return;
            }
        }
        Application.Storage.setValue("phoneResult", status);
    }
}

(:background)
class PhonePairingService extends System.ServiceDelegate {
    private var code = null;

    function initialize() {
        ServiceDelegate.initialize();
    }

    function onTemporalEvent() as Void {
        var now = Time.now().value();
        // A timer registered before this version armed nothing: it starts the hour now.
        if (Application.Storage.getValue("phoneArmed") == null) {
            PhonePairing.arm(now);
        }
        code = PhonePairing.waiting();
        if (code == null) {
            PhonePairing.schedule();
            Background.exit(null);
            return;
        }
        PhonePairing.noteSeen(code, now);
        try {
            PhonePairing.redeem(code, method(:onRedeemed));
        } catch (error) {
            PhonePairing.record(code, -1, null, now);
            PhonePairing.schedule();
            Background.exit(null);
        }
    }

    function onRedeemed(status as Lang.Number, data as Communications.ContentType or Null) as Void {
        PhonePairing.record(code, status, data, Time.now().value());
        PhonePairing.schedule();
        Background.exit(null);
    }
}
