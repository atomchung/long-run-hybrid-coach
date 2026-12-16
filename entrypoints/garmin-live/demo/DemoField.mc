import Toybox.Activity;
import Toybox.Lang;
import Toybox.System;

// A scripted 140-second run for the simulator and store screenshots, built with
// `build.py --demo`. It feeds the field made-up readings and never touches the network.
// The timer passes the hour twenty seconds in, so both widths of the middle row show. The run
// speeds up through every speed form and back down, with the median fixed and the windows
// short (DemoRide) so all of it fits in the loop.
(:demo)
function newCoachField() {
    return new DemoField();
}

class DemoPairing extends Pairing {
    var paired = false;

    function initialize() {
        Pairing.initialize("https://example.invalid");
    }

    function binding() { return paired ? WatchBinding.make(COACH_SERVER, "demo", "t***@example.com", null) : null; }
    function account() { return "t***@example.com"; }
    function shownCode() { return "K7P4 QX9A"; }
    function resting() { return false; }
    function failing() { return false; }
    function pump(ticks) { }
    function forget() { }
}

class DemoUpload extends LiveUpload {
    function initialize() {
        LiveUpload.initialize("https://example.invalid/v1/live-run/samples", "demo");
    }

    function post(payload as Lang.Dictionary) as Void { }
    function cancelRequest() as Void { }
    function plannedSteps() { return 2; }
}

// The speed forms on a short clock: a 5-second average, a 6-second hold, and a median fixed at
// the demo's easy pace, which a real run's median would hardly move from in a few minutes.
class DemoRide extends Ride {
    function initialize() {
        Ride.initialize(5, 5, 6);
    }

    function median() {
        return 2.5;
    }
}

class DemoField extends LiveCoachField {
    private var second = 0;
    private var metres = 4700.0;
    private var demoPairing = null;

    function initialize() {
        LiveCoachField.initialize();
    }

    function newPairing(origin) {
        demoPairing = new DemoPairing();
        return demoPairing;
    }

    function newUpload(endpoint, credential) {
        return new DemoUpload();
    }

    function newRide() {
        return new DemoRide();
    }

    // The code shows in the demo whatever the setting says.
    function codeSwitchedOn() {
        return true;
    }

    // A fixed set, so the scripted heart rates land in zones 2 and 5 on the top arc. The
    // profile's own zones are printed to show whether a data field can read them.
    function heartRateZones() {
        System.println("heart-rate zones from the profile: " + LiveCoachField.heartRateZones());
        return [95, 114, 133, 152, 171, 190];
    }

    // 0-9 before the start (the code, then the paired account); 10-29 easy running; 30-49 ten
    // percent faster (the scooter); 50-69 eighteen percent (the box car); 70-89 thirty percent
    // (the cape, heart rate in zone 5); 90-109 easy again, stepping back down; 110-123 the km
    // flag and two workout steps, the second the last; 124-129 walking; 130-134 paused; then
    // running with no heart rate.
    function compute(info as Activity.Info) as Void {
        var s = second % 140;
        second += 1;
        if (s == 0) {
            metres = 4700.0;
            finish();
        }
        demoPairing.paired = s >= 5;
        var hr = 125 + s % 2;
        var speed = 2.50;
        var cadence = 84;
        var state = Activity.TIMER_STATE_ON;
        if (s < 10) {
            state = Activity.TIMER_STATE_OFF;
            speed = 0.0;
        } else if (s < 30) {
            speed = 2.50;
        } else if (s < 50) {
            speed = 2.75;
            hr = 138 + s % 2;
        } else if (s < 70) {
            speed = 2.95;
            hr = 150 + s % 2;
        } else if (s < 90) {
            speed = 3.25;
            hr = 176 + s % 3;
            cadence = 92;
        } else if (s < 124) {
            if (s == 110) {
                metres = 4985.0;
            }
            if (s == 116 || s == 121) {
                onWorkoutStepComplete();
            }
        } else if (s < 130) {
            hr = 112;
            speed = 1.40;
            cadence = 55;
        } else if (s < 135) {
            hr = 124;
            speed = 0.0;
            state = Activity.TIMER_STATE_PAUSED;
        } else {
            hr = null;
            speed = 2.60;
        }
        if (state == Activity.TIMER_STATE_ON) {
            metres += speed;
        }
        var fake = new Activity.Info();
        fake.currentHeartRate = hr;
        fake.currentSpeed = speed;
        fake.currentCadence = cadence;
        fake.timerState = state;
        fake.timerTime = (s < 10) ? 0 : (3580 + s) * 1000;
        fake.elapsedDistance = (s < 10) ? 0.0 : metres;
        LiveCoachField.compute(fake);
    }

    // check_devices.py reads these lines: the script's second, and the memory after drawing it.
    function onUpdate(dc) {
        LiveCoachField.onUpdate(dc);
        var stats = System.getSystemStats();
        System.println("DEMO s=" + ((second + 139) % 140) + " used=" + stats.usedMemory + " total=" + stats.totalMemory
            + " watch=" + System.getDeviceSettings().partNumber);
    }
}
