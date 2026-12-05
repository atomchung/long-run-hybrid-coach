import Toybox.Application;
import Toybox.Background;
import Toybox.Lang;
import Toybox.Test;
import Toybox.Time;

const PHONE_KEYS = ["watchBinding", "credential", "account", "phoneArmed", "phoneQuick", "phoneTried", "phoneSeenCode",
    "phoneSeenAt", "phoneAt", "phoneResult"];

function clearPhonePairing() as Void {
    Application.Properties.setValue("pairingCode", "");
    CodeSetting.set(false);
    for (var i = 0; i < PHONE_KEYS.size(); i += 1) {
        Application.Storage.deleteValue(PHONE_KEYS[i]);
    }
}

(:test)
function onlyWhatCanBeACodeIsReadFromTheSettings(logger) {
    Test.assert("K7P4QX9A".equals(PhonePairing.normalize("k7p4-qx9a")));
    Test.assert("K7P4QX9A".equals(PhonePairing.normalize(" K7P4 QX9A ")));
    // The value the probe beta left on the watch is not one: 1 is not in the alphabet.
    Test.assert(PhonePairing.normalize("TEST1234") == null);
    Test.assert(PhonePairing.normalize("") == null);
    Test.assert(PhonePairing.normalize("K7P4QX9") == null);
    Test.assert(PhonePairing.normalize("K7P4QX9AB") == null);
    Test.assert(PhonePairing.normalize("K7P4QX9O") == null);
    Test.assert(PhonePairing.normalize(12345678) == null);
    Test.assert(PhonePairing.normalize(null) == null);
    return true;
}

(:test)
function itLooksOftenAtFirstThenRarelyThenNotAtAll(logger) {
    var armed = 1000000;
    Test.assert(PhonePairing.every(false, null, null, armed) == PhonePairing.FAST);
    Test.assert(PhonePairing.every(false, armed, null, armed) == PhonePairing.FAST);
    Test.assert(PhonePairing.every(false, armed, null, armed + 3599) == PhonePairing.FAST);
    Test.assert(PhonePairing.every(false, armed, null, armed + 3600) == PhonePairing.SLOW);
    Test.assert(PhonePairing.every(false, armed, null, armed + 604799) == PhonePairing.SLOW);
    Test.assert(PhonePairing.every(false, armed, null, armed + 604800) == null);
    Test.assert(PhonePairing.every(true, armed, null, armed) == null);
    // Run opened unpaired: an hour of quick looks, and the week is not extended.
    var opened = armed + 604800 * 2;
    Test.assert(PhonePairing.every(false, armed, opened, opened + 3599) == PhonePairing.FAST);
    Test.assert(PhonePairing.every(false, armed, opened, opened + 3600) == null);
    Test.assert(PhonePairing.every(false, armed, armed + 86400, armed + 86400 + 3600) == PhonePairing.SLOW);
    Test.assert(PhonePairing.every(true, armed, opened, opened) == null);
    Test.assert(PhonePairing.FAST == 300 && PhonePairing.SLOW == 1800);
    return true;
}

function registeredEvery() {
    var have = Background.getTemporalEventRegisteredTime();
    return (have instanceof Time.Duration) ? have.value() : have;
}

// A watch never paired, nothing in the settings, Run opened once a day: a week after the
// install, each opening leaves a timer for an hour and none after it.
(:test)
function openingRunDailyAfterAWeekLeavesNoTimerAfterTheHour(logger) {
    clearPhonePairing();
    var installed = 1795000000;
    PhonePairing.arm(installed);
    PhonePairing.scheduleAt(installed);
    Test.assert(registeredEvery() == PhonePairing.FAST);
    PhonePairing.scheduleAt(installed + 3600);
    Test.assert(registeredEvery() == PhonePairing.SLOW);
    for (var day = 1; day <= 9; day += 1) {
        var opened = installed + day * 86400;
        PhonePairing.armQuick(opened);
        PhonePairing.scheduleAt(opened);
        Test.assert(registeredEvery() == PhonePairing.FAST);
        PhonePairing.scheduleAt(opened + 3600);
        var after = registeredEvery();
        logger.debug("day " + day.toString() + " after the hour: " + after);
        Test.assert(day < 7 ? after == PhonePairing.SLOW : after == null);
    }
    // Paired: no timer, whatever was armed.
    PhonePairing.armQuick(installed + 10 * 86400);
    WatchBinding.save(WatchBinding.make(COACH_SERVER, "device-credential", null, null));
    PhonePairing.scheduleAt(installed + 10 * 86400);
    Test.assert(registeredEvery() == null);
    clearPhonePairing();
    return true;
}

(:test)
function aCodeWaitsUntilTheServerAnswersItOrTheFieldIsPaired(logger) {
    clearPhonePairing();
    Test.assert(PhonePairing.waiting() == null);
    Application.Properties.setValue("pairingCode", "TEST1234");
    Test.assert(PhonePairing.waiting() == null);
    Application.Properties.setValue("pairingCode", "k7p4 qx9a");
    Test.assert("K7P4QX9A".equals(PhonePairing.waiting()));
    // No phone: asked again on the next look.
    PhonePairing.record("K7P4QX9A", -104, null, 1000);
    Test.assert("K7P4QX9A".equals(PhonePairing.waiting()));
    Test.assert(Application.Storage.getValue("phoneResult") == -104);
    // The server's ceiling for everyone: the code is kept and asked again too.
    PhonePairing.record("K7P4QX9A", 429, {"error" => "rate_limited"}, 1050);
    Test.assert("K7P4QX9A".equals(PhonePairing.waiting()));
    Test.assert(Application.Storage.getValue("phoneResult") == 429);
    // A reply that is not one is not an answer either.
    PhonePairing.record("K7P4QX9A", 200, {"status" => "issued"}, 1100);
    Test.assert("K7P4QX9A".equals(PhonePairing.waiting()) && !PhonePairing.paired());
    // Refused: never sent again, until another code is pasted.
    PhonePairing.record("K7P4QX9A", 200, {"status" => "invalid"}, 1200);
    Test.assert(PhonePairing.waiting() == null);
    Test.assert("no".equals(Application.Storage.getValue("phoneResult")) && !PhonePairing.paired());
    Application.Properties.setValue("pairingCode", "M2N3PQ4R");
    Test.assert("M2N3PQ4R".equals(PhonePairing.waiting()));
    clearPhonePairing();
    return true;
}

(:test)
function anIssuedCodeStoresWhatTheCodeOnTheWatchWould(logger) {
    clearPhonePairing();
    Application.Properties.setValue("pairingCode", "K7P4QX9A");
    PhonePairing.record("K7P4QX9A", 200, {"status" => "issued", "credential" => "device-credential",
        "account_label" => "t***@gmail.com"}, 1000);
    Test.assert(PhonePairing.paired() && PhonePairing.waiting() == null);
    // The keys Pairing reads: the field uploads with it and shows the account.
    var pairing = new Pairing("https://example.invalid");
    Test.assert("device-credential".equals(pairing.credential()));
    Test.assert("t***@gmail.com".equals(pairing.account()));
    Test.assert(PhonePairing.every(PhonePairing.paired(), 1000, 1000, 1000) == null);
    // No label: none shown, and none left over from before.
    clearPhonePairing();
    Application.Storage.setValue("account", "old***@gmail.com");
    Application.Properties.setValue("pairingCode", "K7P4QX9A");
    PhonePairing.record("K7P4QX9A", 200, {"status" => "issued", "credential" => "c2", "account_label" => null}, 1000);
    Test.assert(pairing.account() == null && "c2".equals(pairing.credential()));
    clearPhonePairing();
    return true;
}

(:test)
function aNewCodeStartsAnHourOfQuickLooks(logger) {
    clearPhonePairing();
    PhonePairing.arm(10);
    PhonePairing.noteSeen("K7P4QX9A", 5000);
    Test.assert(Application.Storage.getValue("phoneArmed") == 5000);
    Test.assert(Application.Storage.getValue("phoneSeenAt") == 5000);
    Application.Properties.setValue("pairingCode", "K7P4QX9A");
    PhonePairing.record("K7P4QX9A", -104, null, 5000);
    // The same code seen again keeps its first sighting and its last answer.
    PhonePairing.noteSeen("K7P4QX9A", 9000);
    Test.assert(Application.Storage.getValue("phoneSeenAt") == 5000);
    Test.assert(Application.Storage.getValue("phoneResult") == -104);
    // Another code clears the last one's answer.
    PhonePairing.noteSeen("M2N3PQ4R", 9500);
    Test.assert(Application.Storage.getValue("phoneSeenAt") == 9500);
    Test.assert(Application.Storage.getValue("phoneResult") == null);
    clearPhonePairing();
    return true;
}

(:test)
function aPastedCodeShowsWhereItIsInTheRowOfZeros(logger) {
    clearPhonePairing();
    CodeSetting.set(true);
    var field = new ShowingField();
    field.unpaired(true, 1000);
    // Nothing that can be a code: the watch's own code, as before.
    Application.Properties.setValue("pairingCode", "TEST1234");
    var lines = field.bannerLines();
    Test.assert(lines[0].equals("K7P4 QX9A") && lines[1] == null);
    // Pasted, not yet seen by the background service. Only the first four show.
    Application.Properties.setValue("pairingCode", "m2n3pq4r");
    lines = field.bannerLines();
    Test.assert(lines[0].equals("M2N3 ****") && lines[1].equals("--:--"));
    // Seen and tried without the phone, then tried again later.
    PhonePairing.noteSeen("M2N3PQ4R", 1795920000);
    PhonePairing.record("M2N3PQ4R", -104, null, 1795920000);
    lines = field.bannerLines();
    logger.debug(lines[1]);
    Test.assert(lines[0].equals("M2N3 ****") && lines[1].length() == 10 && lines[1].find(" -104") == 5);
    PhonePairing.record("M2N3PQ4R", 404, null, 1795920300);
    lines = field.bannerLines();
    logger.debug(lines[1]);
    Test.assert(lines[1].length() == 15 && lines[1].find(" 404") == 11);
    // Refused: the watch's own code is back on top, and the refusal under it.
    PhonePairing.record("M2N3PQ4R", 200, {"status" => "invalid"}, 1795920600);
    lines = field.bannerLines();
    Test.assert(lines[0].equals("K7P4 QX9A") && lines[1].equals("M2N3 **** no"));
    // The masked part is never on the row, waiting or refused.
    Test.assert(lines[0].find("PQ4R") == null && lines[1].find("PQ4R") == null);
    clearPhonePairing();
    return true;
}

// Pasting is the main way to pair, so a pasted code shows its row with the code on the
// watch switched off, and the refusal sits on its second line.
(:test)
function aPastedCodeShowsWithTheCodeSwitchedOff(logger) {
    clearPhonePairing();
    var field = new ShowingField();
    field.unpaired(true, 1000);
    Test.assert(field.bannerLines() == null);
    Application.Properties.setValue("pairingCode", "M2N3PQ4R");
    var lines = field.bannerLines();
    Test.assert(lines[0].equals("M2N3 ****") && lines[1].equals("--:--"));
    PhonePairing.noteSeen("M2N3PQ4R", 1795920000);
    PhonePairing.record("M2N3PQ4R", 200, {"status" => "invalid"}, 1795920300);
    lines = field.bannerLines();
    logger.debug(lines[1]);
    Test.assert(lines[0].equals("M2N3 ****") && lines[1].length() == 14 && lines[1].find(" no") == 11);
    Test.assert(PhonePairing.waiting() == null && field.shown.pumps == 0);
    clearPhonePairing();
    return true;
}

(:test)
function productCodesChooseOneOriginAndRedeemOnlyTheirBody(logger) {
    var plugin = PhonePairing.normalize(" p-k7p4 qx9a ");
    Test.assert("P-K7P4QX9A".equals(plugin));
    Test.assert(PLUGIN_SERVER.equals(PhonePairing.originFor(plugin)));
    Test.assert("K7P4QX9A".equals(PhonePairing.lookupCode(plugin)));
    var full = PhonePairing.normalize("P7P4-QX9A");
    Test.assert(COACH_SERVER.equals(PhonePairing.originFor(full)));
    Test.assert("P7P4QX9A".equals(PhonePairing.lookupCode(full)));
    Test.assert(PhonePairing.normalize("P-K7P4QX9") == null);
    Test.assert(plugin.equals(PhonePairing.normalize("PK7P4QX9A")));
    Test.assert(PhonePairing.normalize("X-K7P4QX9A") == null);
    return true;
}

(:test)
function failedAndSupersededSwitchesKeepTheCurrentAccount(logger) {
    clearPhonePairing();
    var old = WatchBinding.make(COACH_SERVER, "old-device", "old", null);
    WatchBinding.save(old);
    var code = "P-K7P4QX9A";
    Application.Properties.setValue("pairingCode", code);
    if (PLUGIN_SERVER.length() == 0) {
        Test.assert(PhonePairing.waiting() == null && WatchBinding.read()["credential"].equals("old-device"));
        clearPhonePairing();
        return true;
    }
    Test.assert(code.equals(PhonePairing.waiting()));
    PhonePairing.record(code, -104, null, 100);
    Test.assert(code.equals(PhonePairing.waiting()));
    PhonePairing.record(code, 200, {"status" => "invalid"}, 110);
    Test.assert(PhonePairing.waiting() == null);
    Test.assert(WatchBinding.read()["credential"].equals("old-device"));
    var next = "P-M2N3PQ4R";
    Application.Properties.setValue("pairingCode", next);
    var issued = {"status" => "issued", "credential" => "new-device", "account_label" => "new"};
    PhonePairing.record(code, 200, issued, 120);
    Test.assert(WatchBinding.read()["origin"].equals(COACH_SERVER));
    PhonePairing.record(next, 200, issued, 130);
    var current = WatchBinding.read();
    Test.assert(current["origin"].equals(PLUGIN_SERVER) && current["credential"].equals("new-device"));
    Test.assert(current["account"].equals("new") && PhonePairing.waiting() == null);
    clearPhonePairing();
    return true;
}

(:test)
function legacyPairingSurvivesTheUpdateWithoutRedeemingAnOldSetting(logger) {
    clearPhonePairing();
    Application.Storage.setValue("credential", "legacy");
    Application.Storage.setValue("account", "existing");
    Application.Properties.setValue("pairingCode", "K7P4QX9A");
    PhonePairing.adoptLegacy();
    var current = WatchBinding.read();
    if (ALLOW_LEGACY_FULL) {
        Test.assert(current["origin"].equals(COACH_SERVER) && current["credential"].equals("legacy"));
        Test.assert(current["account"].equals("existing") && PhonePairing.waiting() == null);
    } else {
        Test.assert(current == null);
    }
    clearPhonePairing();
    return true;
}

(:test)
function sameEmailAndMissingEmailStillIdentifyTheBoundProduct(logger) {
    clearPhonePairing();
    var field = new LiveCoachField();
    var label = "r***@example.com";
    WatchBinding.save(WatchBinding.make(COACH_SERVER, "old", label, 1));
    Test.assert(field.bannerLines()[0].equals("Full r***"));
    if (PLUGIN_SERVER.length() > 0) {
        WatchBinding.save(WatchBinding.make(PLUGIN_SERVER, "new", label, 2));
        Test.assert(field.bannerLines()[0].equals("Plugin r***"));
        Test.assert(field.bannerLines()[1].equals("@example.com"));
        WatchBinding.save(WatchBinding.make(PLUGIN_SERVER, "no-label", null, 3));
        Test.assert(field.bannerLines()[0].equals("Plugin") && field.bannerLines()[1] == null);
        Application.Properties.setValue("pairingCode", "K7P4QX9A");
        PhonePairing.noteSeen("K7P4QX9A", 10);
        PhonePairing.record("K7P4QX9A", 200, {"status" => "invalid"}, 11);
        var lines = field.bannerLines();
        Test.assert(lines[0].equals("Plugin") && lines[1].equals("Code refused"));
    }
    clearPhonePairing();
    return true;
}
