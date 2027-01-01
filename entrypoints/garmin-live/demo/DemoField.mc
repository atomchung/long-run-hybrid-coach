import Toybox.Activity;
import Toybox.Lang;
import Toybox.System;

// A scripted 228-second run for the simulator and store screenshots, built with
// `build.py --demo`. It feeds the field made-up readings and never touches the network.
// The timer passes the hour twenty seconds in, so both widths of the middle row show. The run
// speeds up through every speed form and back down, with the median fixed and the windows
// short (DemoRide) so all of it fits in the loop. Then the recap page after the stop button,
// four made-up runs, and last a run without a workout, which goes
// through the scenes a kilometre or mile at a time, fourteen seconds of each.
//
// With STOPS filled in (`build.py --demo --stops`) it hurries from one of those seconds to the
// next, STRIDE seconds of the script to each one on the clock, and holds each for a screenshot.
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
    static const LENGTH = 228;
    static const TOUR = 172;
    static const STOPS = [];
    static const STRIDE = 4;
    static const HOLD = 2;
    private var second = 0;
    private var played = 0;
    private var held = 0;
    private var steps = 1;
    private var metres = 4700.0;
    private var lap = 1000.0;
    private var demoPairing = null;

    function initialize() {
        LiveCoachField.initialize();
        if (System.getDeviceSettings().distanceUnits == System.UNIT_STATUTE) {
            lap = 1609.344;
        }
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

    function fastStep() { return (second + LENGTH - 1) % LENGTH < TOUR; }

    function clock() { return played * 1000; }

    // A heart-rate target met while running easy, a pace target on the scooter, and, slowing
    // down again, a heart rate above its target. The other scenes show the zones.
    function stepProgress() {
        var s = (second + LENGTH - 1) % LENGTH;
        if (s >= 10 && s < 30) { return [RunMath.clock((100 - s) * 1000), "400m"]; }
        if (s >= 30 && s < 50) { return [((50 - s) * 10).format("%d") + "m", "1:30"]; }
        return null;
    }

    function stepTarget() {
        var s = (second + LENGTH - 1) % LENGTH;
        if (s >= 10 && s < 30) {
            return [StepTarget.HEART_RATE, 118.0, 132.0];
        }
        if (s >= 30 && s < 50) {
            return [StepTarget.SPEED, 2.6, 2.85];
        }
        return (s >= 90 && s < 110) ? [StepTarget.HEART_RATE, 105.0, 120.0] : null;
    }

    // Four finished runs, from nothing but repeated seconds: a fast start, a long run that got
    // harder, four reps, and a run that turned into a walk.
    function madeUpRun(which) as Lang.Dictionary {
        var run = new RunRecap(1000.0);
        run.add(300, 2.2, 120, 76, false, 0.0);
        if (which == 0) {
            for (var i = 0; i < 90; i += 1) {
                var easy = i < 40;
                run.add(20, (easy ? 2.42 : 2.17) + 0.05 * ((i * 7) % 5 - 2) / 2, (easy ? 135 : 139) + i % 3, 77, false, 0.0);
            }
        } else if (which == 1) {
            for (var i = 0; i < 100; i += 1) {
                run.add(30, 2.22 + 0.04 * ((i * 7) % 5 - 2) / 2, 137 + i * 16 / 100, 77, false, 0.0);
            }
        } else if (which == 2) {
            run.add(300, 2.2, 130, 76, false, 0.0);
            run.lap();
            var fast = [3.17, 3.23, 3.23, 3.29];
            for (var i = 0; i < 4; i += 1) {
                run.add(180, fast[i], 158, 82, false, 0.0);
                run.lap();
                run.add(180, 1.9, 138, 68, false, 0.0);
                run.lap();
            }
        } else {
            for (var i = 0; i < 64; i += 1) {
                run.add(10, 2.1, 130, 76, false, 0.0);
            }
            for (var i = 0; i < 114; i += 1) {
                run.add(10, 1.5, 95, 56, false, 0.0);
            }
        }
        if (which == 1) {
            return run.stopped(3300000, 7310.0, 145, 84, lap, true);
        }
        return run.result();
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
    // running with no heart rate; 140-171 the recap pages; 172-227 the run without a workout:
    // each fourteen seconds pass a distance flag in the fourth and change the scene in the ninth.
    function compute(info as Activity.Info) as Void {
        if (held > 0) {
            held -= 1;
        } else {
            steps = STOPS.size() > 0 ? STRIDE : 1;
        }
    }

    private function stopHere() {
        return STOPS.indexOf((second + LENGTH - 1) % LENGTH) >= 0;
    }

    // One second of the script.
    private function play() as Void {
        var s = second % LENGTH;
        second += 1;
        played += 1;
        if (s == 0) {
            metres = 4700.0;
            show(null);
            finish();
        }
        if (s == TOUR) {
            show(null);
            finish();
        }
        if (s >= TOUR && (s - TOUR) % 14 == 0) {
            metres = ((s - TOUR) / 14 + 1) * lap - 10.0;
        }
        // Give the indoor example time for both totals and completed traces.
        if (s == 140 || s == 147 || s == 157 || s == 164) {
            show(madeUpRun(s == 140 ? 0 : (s == 147 ? 1 : (s == 157 ? 2 : 3))));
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
        } else if (s < 140) {
            hr = null;
            speed = 2.60;
        } else if (s >= TOUR) {
            speed = 3.25;
        } else {
            speed = 0.0;
            state = Activity.TIMER_STATE_STOPPED;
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
    // Hurrying draws every second too, several in one update. More than that take longer than a
    // watch allows, so a larger stride draws only the last.
    function onUpdate(dc) {
        if (steps == 0) {
            draw(dc);
        }
        while (steps > 0) {
            play();
            steps -= 1;
            if (stopHere()) {
                steps = 0;
                held = HOLD;
            }
            if (steps == 0 || STRIDE <= 4) {
                draw(dc);
            }
        }
    }

    private function draw(dc) as Void {
        LiveCoachField.onUpdate(dc);
        var stats = System.getSystemStats();
        System.println("DEMO s=" + ((second + LENGTH - 1) % LENGTH) + " used=" + stats.usedMemory + " total=" + stats.totalMemory
            + " watch=" + System.getDeviceSettings().partNumber);
    }
}
