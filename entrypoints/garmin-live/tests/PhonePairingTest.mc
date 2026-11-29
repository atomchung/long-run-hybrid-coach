import Toybox.Application;
import Toybox.Lang;
import Toybox.Test;

const PHONE_KEYS = ["credential", "account", "phoneArmed", "phoneTried", "phoneSeenCode", "phoneSeenAt",
    "phoneAt", "phoneResult"];

function clearPhonePairing() as Void {
    Application.Properties.setValue("pairingCode", "");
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
    Test.assert(PhonePairing.every(false, null, armed) == PhonePairing.FAST);
    Test.assert(PhonePairing.every(false, armed, armed) == PhonePairing.FAST);
    Test.assert(PhonePairing.every(false, armed, armed + 3599) == PhonePairing.FAST);
    Test.assert(PhonePairing.every(false, armed, armed + 3600) == PhonePairing.SLOW);
    Test.assert(PhonePairing.every(false, armed, armed + 604799) == PhonePairing.SLOW);
    Test.assert(PhonePairing.every(false, armed, armed + 604800) == null);
    Test.assert(PhonePairing.every(true, armed, armed) == null);
    Test.assert(PhonePairing.FAST == 300 && PhonePairing.SLOW == 1800);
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
    Test.assert(PhonePairing.every(PhonePairing.paired(), 1000, 1000) == null);
    // No label: none shown, and none left over from before.
    clearPhonePairing();
    Application.Storage.setValue("account", "old***@gmail.com");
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
    var field = new ShowingField();
    field.unpaired(true, 1000);
    // Nothing that can be a code: the watch's own code, as before.
    Application.Properties.setValue("pairingCode", "TEST1234");
    var lines = field.bannerLines();
    Test.assert(lines[0].equals("K7P4 QX9A") && lines[1] == null);
    // Pasted, not yet seen by the background service.
    Application.Properties.setValue("pairingCode", "m2n3pq4r");
    lines = field.bannerLines();
    Test.assert(lines[0].equals("M2N3 PQ4R") && lines[1].equals("--:--"));
    // Seen and tried without the phone, then tried again later.
    PhonePairing.noteSeen("M2N3PQ4R", 1795920000);
    PhonePairing.record("M2N3PQ4R", -104, null, 1795920000);
    lines = field.bannerLines();
    logger.debug(lines[1]);
    Test.assert(lines[0].equals("M2N3 PQ4R") && lines[1].length() == 10 && lines[1].find(" -104") == 5);
    PhonePairing.record("M2N3PQ4R", 404, null, 1795920300);
    lines = field.bannerLines();
    logger.debug(lines[1]);
    Test.assert(lines[1].length() == 15 && lines[1].find(" 404") == 11);
    // Refused: the watch's own code is back on top, and the refusal under it.
    PhonePairing.record("M2N3PQ4R", 200, {"status" => "invalid"}, 1795920600);
    lines = field.bannerLines();
    Test.assert(lines[0].equals("K7P4 QX9A") && lines[1].equals("M2N3 PQ4R no"));
    clearPhonePairing();
    return true;
}
