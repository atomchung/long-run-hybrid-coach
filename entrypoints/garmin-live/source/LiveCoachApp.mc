import Toybox.Activity;
import Toybox.Application;
import Toybox.Graphics;
import Toybox.Lang;
import Toybox.System;
import Toybox.Time;
import Toybox.UserProfile;
import Toybox.WatchUi;

(:background)
class LiveCoachApp extends Application.AppBase {
    private var field;

    function initialize() {
        AppBase.initialize();
    }

    function getInitialView() {
        lookAgainForPastedCode();
        field = newCoachField();
        return [field];
    }

    function getServiceDelegate() {
        return [new PhonePairingService()];
    }

    // The field's menu on the watch, from the run's menu: "Show pairing code on the watch".
    function getSettingsView() {
        return [new CodeSettingMenu(), new CodeSettingDelegate()];
    }

    // Installed or updated from the phone, the field starts looking for a pasted code in
    // the background, Run closed, for up to a week; Run opening unpaired or a setting
    // changed while it is open adds an hour of quick looks. Paired, it stops.
    function onAppInstall() as Void {
        lookForPastedCode();
    }

    function onAppUpdate() as Void {
        PhonePairing.adoptLegacy();
        lookForPastedCode();
    }

    function onSettingsChanged() as Void {
        lookAgainForPastedCode();
        WatchUi.requestUpdate();
    }

    function onBackgroundData(data) as Void {
        if (field != null) { field.bindingChanged(); }
        WatchUi.requestUpdate();
    }

    function lookForPastedCode() as Void {
        if (!PhonePairing.paired()) {
            PhonePairing.arm(Time.now().value());
        }
        PhonePairing.schedule();
    }

    function lookAgainForPastedCode() as Void {
        if (!PhonePairing.paired() || PhonePairing.waiting() != null) {
            PhonePairing.armQuick(Time.now().value());
        }
        PhonePairing.schedule();
    }

    function onStop(state) {
        if (field != null) {
            field.finish();
        }
    }
}

(:live)
function newCoachField() {
    return new LiveCoachField();
}

// A code pasted in the field's settings on the phone, for the row of zeros while the field
// is not paired: its first four characters, the rest masked because the code alone redeems
// for the account's credential and the way to report a problem is a photo of this row; then
// when the background service first saw it, when it last asked the server and what came back ("no" refused; a number is the
// request's status, such as -104 when the phone was out of reach), and whether the server
// refused it. "--:--" until the service has seen it. Null when the setting holds nothing
// that can be a code.
function pastedCodeLines() {
    var pasted = PhonePairing.setting();
    if (pasted == null) {
        return null;
    }
    var first = pasted.substring(0, 4) + " ****";
    if (!pasted.equals(Application.Storage.getValue("phoneSeenCode"))) {
        return [first, "--:--", false];
    }
    var seen = Application.Storage.getValue("phoneSeenAt");
    var second = RunMath.wallClock(seen);
    var asked = Application.Storage.getValue("phoneAt");
    var result = Application.Storage.getValue("phoneResult");
    if (asked instanceof Lang.Number) {
        if (asked != seen) {
            second += " " + RunMath.wallClock(asked);
        }
        if (result instanceof Lang.Number) {
            second += " " + result.format("%d");
        } else if (result instanceof Lang.String) {
            second += " " + result;
        }
    }
    return [first, second, "no".equals(result)];
}

// The Coach running field. A full data page: the heart-rate zone on the top arc, heart rate
// large, pace, time and distance under icons, and the mascot running a scene that scrolls
// past at the runner's real speed. Each kilometre takes it to the next scene and form; in an
// interval session the forms come with the fast parts instead (Ride). There are no words on it
// while running; before the run it shows the pairing code or the account it sends to, and after
// the stop button the run's recap (RunRecap, RecapPage).
//
// Underneath: unpaired, it shows nothing about pairing unless the athlete turned on "Show
// pairing code on the watch" (CodeSetting) or pasted a code in its settings; paired, it sends
// a sample about every five seconds while running.
class LiveCoachField extends WatchUi.DataField {
    static const SAMPLES_PATH = "/v1/live-run/samples";
    // The scenes a run without repeats goes through, a kilometre (or mile) each: the levels of
    // Ride, the trail first and again after the stars.
    static const PLACES = 4;
    // Metres after which a passed flag has scrolled off the left edge.
    static const FLAG_GONE = 10.5;

    // How the link to the Coach is doing, drawn as an icon.
    enum {
        LINK_OK,
        LINK_READY,
        LINK_CODE,
        LINK_CONNECTING,
        LINK_RETRY,
        LINK_NONE,
        LINK_FAILING,
        LINK_BROKEN,
        // Unpaired with the code switched off: nothing about pairing is drawn.
        LINK_HIDDEN
    }

    private var uploadCredential = null;
    private var uploadOrigin = null;
    private var switchedDuringRun = false;
    private var activeRun = false;
    private var observedStart = null;
    private var pairing = null;
    private var upload = null;
    private var allowRunning = true;
    private var completedSteps = 0;
    private var plannedSteps = null;

    private var zones = null;
    private var unit = 1000.0;
    private var paceUnit = 1000.0;
    private var cadence as CadenceMedian;
    private var ride as Ride;
    // Seconds in a row the run has not been running: walking, standing or a missing speed.
    private var still = 0;
    // Seconds in a row it has been running, and whether the mascot is off its scooter or car.
    private var ranFor = 0;
    private var onFoot = true;
    // Whether this run has turned out to be an interval session; true until the run ends.
    private var repeats = false;
    private var hr = null;
    private var speed = null;
    private var timerMs = 0;
    private var metres = 0.0;
    private var timer = Activity.TIMER_STATE_OFF;
    private var frame = 0;
    private var walking = false;
    private var moving = false;
    private var passed = 0;
    private var counting = false;
    private var cheerUntil = 0;
    private var stampUntil = 0;
    private var doneUntil = 0;
    private var link = LINK_OK;
    private var code = null;
    private var retrySince = null;
    private var sprites as Lang.Dictionary = {};
    private var recap as RunRecap;
    private var indoor = false;
    private var summaryMs = null;
    private var summaryDistance = null;
    private var meanHeart = null;
    private var meanCadence = null;
    private var stepMs = null;
    private var stepMetres = null;
    private var measuredMs = null;
    private var measuredMetres = null;
    // What the page after the stop button shows (RunRecap.result) and since when, or null.
    private var stopped = null;
    private var stoppedAt = 0;
    // Whether this watch lets a data field read the workout step; unknown until it is asked.
    private var stepReadable = true;
    private var step = null;
    private var nextStep = null;
    // Speed evened out over a few seconds, for the target arc's mark.
    private var smoothSpeed = null;

    function initialize() {
        DataField.initialize();
        AppVersion.save();
        cadence = new CadenceMedian();
        ride = newRide();
        var settings = System.getDeviceSettings();
        unit = (settings.distanceUnits == System.UNIT_STATUTE) ? 1609.344 : 1000.0;
        paceUnit = (settings.paceUnits == System.UNIT_STATUTE) ? 1609.344 : 1000.0;
        recap = new RunRecap(paceUnit);
        readZones();
        var origin = COACH_SERVER;
        if (origin.find("https://") == 0 && origin.length() > 8
                && !origin.substring(origin.length() - 1, origin.length()).equals("/")) {
            pairing = newPairing(origin);
        }
    }

    // The athlete's own Garmin heart-rate zones for this activity, or null if the watch does
    // not give them to a data field.
    private function readZones() as Void {
        zones = heartRateZones();
    }

    function heartRateZones() {
        try {
            return UserProfile.getHeartRateZones(UserProfile.getCurrentSport());
        } catch (error) {
            return null;
        }
    }

    function newPairing(origin) {
        return new Pairing(origin);
    }

    // Speed forms from a 15-second average against the run's median, once a minute of running
    // has set that median, each form held at least 20 seconds.
    function newRide() {
        return new Ride(15, 60, 20);
    }

    function newUpload(endpoint, credential) {
        return new LiveUpload(endpoint, credential);
    }

    private function matchesUpload(binding) {
        if (binding == null) { return uploadCredential == null; }
        return binding["credential"].equals(uploadCredential) && binding["origin"].equals(uploadOrigin);
    }

    function bindingChanged() as Void {
        if (upload != null && !matchesUpload(pairing.binding())) { upload.retire(); }
    }

    function uploader(binding, running, startedAt) {
        var credential = (binding != null) ? binding["credential"] : null;
        var origin = (binding != null) ? binding["origin"] : null;
        if (!matchesUpload(binding)) {
            // An existing uploader owns its requests and receipts. They never move to the
            // new uploader, even when the two accounts use the same product.
            if (activeRun && running) { switchedDuringRun = true; }
            if (upload != null) { upload.retire(); }
            upload = null;
            uploadCredential = credential;
            uploadOrigin = origin;
            plannedSteps = null;
            doneUntil = 0;
        }
        activeRun = running;
        if (!running) {
            switchedDuringRun = false;
        } else if (binding != null && binding["since"] != null) {
            // A field opened during an activity waits for evidence of when it started.
            if (startedAt == null) { return null; }
            if (binding["since"] >= startedAt) { switchedDuringRun = true; }
        }
        if (credential == null || switchedDuringRun) { return null; }
        if (upload == null) { upload = newUpload(origin + SAMPLES_PATH, credential); }
        return upload;
    }

    // Milliseconds that everything on the page is timed by. The demo runs it faster.
    function clock() {
        return System.getTimer();
    }

    function compute(info as Activity.Info) as Void {
        var ticks = clock();
        hr = info.currentHeartRate;
        speed = info.currentSpeed;
        measuredMs = info.timerTime;
        measuredMetres = info.elapsedDistance;
        timerMs = (info.timerTime == null) ? 0 : info.timerTime;
        metres = (info.elapsedDistance == null) ? 0.0 : info.elapsedDistance.toFloat();
        // A missing timer state keeps the last one: reading it as stopped would end the upload
        // session mid-run and split the recap in two.
        if (info.timerState != null) {
            timer = info.timerState;
        }
        moving = timer == Activity.TIMER_STATE_ON && speed != null && speed >= 0.3;
        if (moving) {
            cadence.add(info.currentCadence);
            frame += 1;
        }
        walking = moving && cadence.walking(info.currentCadence);
        readSteps();
        smoothSpeed = !moving ? null : (smoothSpeed == null ? speed : smoothSpeed * 0.7 + speed * 0.3);
        var profile = timer == Activity.TIMER_STATE_ON ? Activity.getProfileInfo() : null;
        if (timer == Activity.TIMER_STATE_ON) {
            // Latch the profile even when it arrives late or disappears at save.
            if (!indoor && indoorProfile(profile)) { indoor = true; }
            recap.add(1, speed, hr, info.currentCadence, walking, info.totalAscent);
        }
        // A stopped sample may arrive before the callback. Ignore zeroed reset totals.
        if (timer != Activity.TIMER_STATE_OFF && (timer == Activity.TIMER_STATE_ON ||
                (info.timerTime != null && info.timerTime > 0 && (summaryMs == null || info.timerTime >= summaryMs)))) {
            if (info.timerTime != null) { summaryMs = info.timerTime; }
            if (info.elapsedDistance != null) { summaryDistance = info.elapsedDistance; }
            if (info.averageHeartRate != null) { meanHeart = info.averageHeartRate; }
            if (info.averageCadence != null) { meanCadence = info.averageCadence; }
        }
        if (timer == Activity.TIMER_STATE_ON && !repeats && (fastStep() || fast(nextStep, null))) {
            repeats = true;
            // A distance change can still be in its first second. End it even then,
            // keeping the speed history and leaving a steady trail's hold alone.
            if (ride.touring && (ride.level != 0 || ride.phase() != null)) {
                ride.settle();
            }
        }
        ride.touring = !repeats;
        // Walking or a pause ends a speed form at once; a second or two without a speed does
        // not, three do. On a tour the place stays, and three seconds of either gait decide
        // whether the mascot rides through it.
        if (moving && !walking) {
            ride.allowed = fastStep();
            ride.add(speed);
            still = 0;
            ranFor += 1;
            if (ranFor >= 3) {
                onFoot = false;
            }
        } else {
            still += 1;
            ranFor = 0;
            if (still >= 3) {
                onFoot = true;
            }
            if (repeats && (walking || still >= 3 || timer != Activity.TIMER_STATE_ON)) {
                ride.settle();
            }
        }
        var whole = RunMath.marksPassed(metres, unit);
        if (timer != Activity.TIMER_STATE_OFF) {
            if (!counting) {
                // A field that starts mid-run takes the distance already run as passed.
                passed = whole;
                counting = true;
            } else if (whole > passed) {
                passed = whole;
                cheerUntil = ticks + 5000;
            }
            if (ride.touring) {
                // The next place waits until the cheer is over and the flag has left the page.
                var leaving = ticks < cheerUntil || (passed > 0 && metres - passed * unit < FLAG_GONE);
                ride.visit(leaving ? ride.level : passed % PLACES);
            }
        }
        send(info, ticks, profile);
    }

    function indoorProfile(profile) {
        return profile != null && StepProgress.indoor(profile.subSport);
    }

    // The workout's current and next step, or nulls outside a workout. Garmin documents them as
    // closed to data fields, yet published fields read them; a watch that refuses is not asked
    // again.
    function readSteps() as Void {
        step = null;
        nextStep = null;
        if (!stepReadable) {
            return;
        }
        if (!(Activity has :getCurrentWorkoutStep)) {
            stepReadable = false;
            return;
        }
        try {
            step = Activity.getCurrentWorkoutStep();
            nextStep = (step == null) ? null : Activity.getNextWorkoutStep();
        } catch (error) {
            stepReadable = false;
        }
    }

    // Whether the run is in the fast part of a workout's repeat. On a watch that keeps the
    // steps to itself, any step after the first of a workout counts.
    function fastStep() {
        if (!stepReadable) {
            return completedSteps > 0;
        }
        return fast(step, nextStep);
    }

    // Whether a step, given the one after it (or null), is the fast part of a repeat.
    private function fast(one, after) {
        if (one == null) {
            return false;
        }
        if (one.intensity == Activity.WORKOUT_INTENSITY_REST || one.intensity == Activity.WORKOUT_INTENSITY_RECOVERY) {
            return false;
        }
        return one.step instanceof Activity.WorkoutIntervalStep || one.intensity == Activity.WORKOUT_INTENSITY_INTERVAL
            || (one.intensity == Activity.WORKOUT_INTENSITY_ACTIVE && after != null
                && (after.intensity == Activity.WORKOUT_INTENSITY_REST || after.intensity == Activity.WORKOUT_INTENSITY_RECOVERY));
    }

    // The range the current step asks for (StepTarget.read), or null.
    function stepTarget() {
        return StepTarget.read(step, zones);
    }

    // The top arc: the step's target when there is one, else the heart-rate zones.
    private function arc(p as Painter) as Void {
        var target = stepTarget();
        if (target == null) {
            Face.arc(p, RunMath.zoneFor(hr, zones));
            return;
        }
        var pulse = target[0] == StepTarget.HEART_RATE;
        var value = pulse ? hr : (moving ? smoothSpeed : null);
        Face.target(p, value == null ? null : StepTarget.place(target, value),
            pulse ? target[1].format("%.0f") : RunMath.pace(target[1], paceUnit),
            pulse ? target[2].format("%.0f") : RunMath.pace(target[2], paceUnit));
    }

    private function send(info as Activity.Info, ticks, profile) as Void {
        if (pairing == null) {
            link = LINK_BROKEN;
            return;
        }
        var now = Time.now().value();
        var binding = pairing.binding();
        var startedAt = info.startTime != null ? info.startTime.value() : observedStart;
        if (startedAt == null && info.elapsedTime != null && info.elapsedTime > 0) {
            startedAt = now - (info.elapsedTime + 999) / 1000;
        }
        var up = uploader(binding, timer != Activity.TIMER_STATE_OFF, startedAt);
        if (up == null) {
            if (binding == null) { unpaired(timer == Activity.TIMER_STATE_OFF, ticks); }
            else { link = LINK_HIDDEN; }
            return;
        }
        code = null;
        // Paired, the switch has done its job; whoever pairs next turns it on again.
        if (CodeSetting.on()) {
            CodeSetting.set(false);
        }
        if (timer == Activity.TIMER_STATE_OFF) {
            up.changeTo("ended", now, ticks);
        } else if (timer == Activity.TIMER_STATE_STOPPED || timer == Activity.TIMER_STATE_PAUSED) {
            // The pause carries the totals at the stop, so the recap is not short by the last
            // seconds between uploads or the step finished in them. The end that follows
            // keeps these: after a reset the activity reads zero.
            up.setExtra(totals(info));
            up.changeTo("paused", now, ticks);
        } else if (timer == Activity.TIMER_STATE_ON && allowRunning) {
            if (profile != null && profile.sport == Activity.SPORT_RUNNING) {
                up.setExtra(totals(info));
                up.sample(now, ticks, info.currentHeartRate, info.currentCadence, info.currentSpeed);
            }
        }
        up.pump(ticks);
        if (up.refused()) {
            var current = pairing.binding();
            if (current != null && uploadCredential.equals(current["credential"])
                    && uploadOrigin.equals(current["origin"])) { pairing.forget(); }
            upload = null;
            unpaired(false, ticks);
            return;
        }
        // The count belongs to the running session: it follows the upload's answer, null
        // included, and is not copied back after finish() cleared it for the next run.
        if (timer == Activity.TIMER_STATE_ON) {
            plannedSteps = up.plannedSteps();
        }
        var status = up.status(ticks);
        if (status.equals("Ready")) {
            link = LINK_READY;
            retrySince = null;
            return;
        }
        if (status.equals("Retry")) {
            if (retrySince == null) {
                retrySince = ticks;
            }
        } else {
            retrySince = null;
        }
        link = (retrySince != null && ticks - retrySince >= 30000) ? LINK_FAILING : LINK_OK;
    }

    private function totals(info as Activity.Info) {
        return {
            "timer_ms" => info.timerTime,
            "distance_m" => info.elapsedDistance,
            "altitude_m" => info.altitude,
            "ascent_m" => info.totalAscent,
            "descent_m" => info.totalDescent,
            "power_w" => (info has :currentPower) ? info.currentPower : null,
            "steps_done" => completedSteps
        };
    }

    // Whether "Show pairing code on the watch" is on. The demo shows its code regardless.
    function codeSwitchedOn() {
        return CodeSetting.on();
    }

    // Pairing happens before a run starts, and only when the athlete asked for the code:
    // switched off, the field asks for nothing and shows nothing about pairing. A field that
    // is not paired during a run sends nothing; a code from before the start is not polled
    // any more, so it is not shown either.
    function unpaired(beforeRun, ticks) as Void {
        code = null;
        if (!codeSwitchedOn()) {
            link = LINK_HIDDEN;
            return;
        }
        if (!beforeRun) {
            link = LINK_NONE;
            return;
        }
        var pasted = PhonePairing.waiting();
        if (pasted != null && pasted.find("P-") == 0) {
            link = LINK_CONNECTING;
            return;
        }
        pairing.pump(ticks);
        code = pairing.shownCode();
        if (code != null) {
            link = LINK_CODE;
        } else if (pairing.resting()) {
            link = LINK_NONE;
        } else {
            link = pairing.failing() ? LINK_RETRY : LINK_CONNECTING;
        }
    }

    // ---------------- drawing ----------------

    function onUpdate(dc as Graphics.Dc) as Void {
        dc.setColor(Ink.BLACK, Ink.BLACK);
        dc.clear();
        if (dc has :setAntiAlias) {
            dc.setAntiAlias(true);
        }
        var screen = System.getDeviceSettings();
        var w = dc.getWidth();
        var h = dc.getHeight();
        if (w * 10 >= screen.screenWidth * 9 && h * 10 >= screen.screenHeight * 9) {
            full(dc, w < h ? w : h);
        } else {
            compact(dc);
        }
    }

    private function full(dc as Graphics.Dc, size) as Void {
        var p = new Painter(dc, size);
        var ticks = clock();
        if (stopped != null) {
            RecapPage.draw(p, recap, stopped, ((ticks - stoppedAt) / 1000).toNumber(), method(:bitmap));
            return;
        }
        arc(p);
        var lines = bannerLines();
        if (lines == null) {
            Face.numbers(p, hr, RunMath.pace(moving ? speed : null, paceUnit), RunMath.clock(timerMs),
                RunMath.distance(metres, unit));
        } else {
            Face.banner(p, hr, lines[0], lines[1]);
        }
        // The lane: the scene of the current level, the next and the last whole-km flags (in an
        // interval session only on the trail), the mascot or its form, then events.
        dc.setClip(p.x(0), p.y(298), p.len(454), p.len(160));
        var g = metres * Face.PX_PER_M;
        var level = ride.level;
        var phase = ride.phase();
        var form = level;
        if (phase == null) {
            scene(p, level, g);
        } else if (level == 3 || ride.from == 3) {
            // Rising into the stars the road falls away below; coming down it rises back.
            var up = level == 3;
            scene(p, 3, g);
            scene(p.shifted(up ? [70, 165][phase] : [150, 60][phase]), up ? ride.from : level, g);
            form = (up || phase == 0) ? 3 : level;
        } else {
            // The next scene comes in from ahead, the way the PacePal face brings in the next
            // place, and the form changes as its edge passes the cyclops.
            var edge = [330, 110][phase];
            dc.setClip(p.x(0), p.y(298), p.x(edge) - p.x(0), p.len(160));
            scene(p, ride.from, g);
            dc.setClip(p.x(edge), p.y(298), p.x(454) - p.x(edge), p.len(160));
            scene(p, level, g);
            dc.setClip(p.x(0), p.y(298), p.len(454), p.len(160));
            form = (phase == 0) ? ride.from : level;
        }
        if ((form == 0 || ride.touring) && timer != Activity.TIMER_STATE_OFF && phase == null) {
            for (var m = passed; m <= passed + 1; m += 1) {
                if (m < 1) {
                    continue;
                }
                var fx = Face.RUN_X + (m * unit - metres) * Face.PX_PER_M;
                if (fx > -60 && fx < 470) {
                    Face.flag(p, fx, m, m <= passed);
                }
            }
        }
        if (!rides(form)) {
            var sprite = spriteFor(ticks);
            var surge = (moving && !walking && frame % 2 == 1) ? 3 : (moving && !walking ? -3 : 0);
            dc.drawBitmap(p.x(Face.SPRITE_X + surge), p.y(Face.SPRITE_Y), bitmap(sprite));
        } else {
            dc.drawBitmap(p.x(Face.RIDE_X), p.y(Face.RIDE_Y), bitmap(rideSprite(form)));
        }
        if (ticks < doneUntil) {
            Face.done(p);
        } else if (ticks < stampUntil) {
            Face.stamp(p);
        } else if (timer == Activity.TIMER_STATE_ON && ticks >= cheerUntil && lines == null) {
            var progress = stepProgress();
            if (progress != null) { Face.progress(p, progress); }
        }
        dc.clearClip();
        drawLink(p);
    }

    function stepProgress() {
        return progressFor(StepTarget.part(step), StepTarget.part(nextStep));
    }

    function progressFor(current, upcoming) {
        if (current == null) { return null; }
        var left = StepProgress.remaining(current.durationType, current.durationValue,
            stepMs, measuredMs, stepMetres, measuredMetres, unit);
        if (left == null) { return null; }
        var following = upcoming == null ? null : StepProgress.label(upcoming.durationType, upcoming.durationValue, unit);
        return [left, following];
    }

    // Whether the mascot is drawn in a level's form. On a tour it gets off to walk, to stand and
    // to cheer a kilometre, and sits through a pause. Among the stars there is no ground to get
    // off to, so it floats on, arms out.
    private function rides(form) {
        if (form == 0) {
            return false;
        }
        if (!ride.touring) {
            return true;
        }
        if (timer == Activity.TIMER_STATE_PAUSED || timer == Activity.TIMER_STATE_STOPPED) {
            return false;
        }
        return form == 3 || (!onFoot && clock() >= cheerUntil);
    }

    // What replaces pace, time and distance before the run, while all three read zero: the
    // pairing code on one line, a code pasted on the phone and how it is going on two, or
    // the account this watch sends to on two. Null keeps the numbers.
    function bannerLines() {
        if (timer == Activity.TIMER_STATE_OFF && pairing != null && pairing.credential() == null) {
            var pasted = pastedCodeLines();
            if (pasted != null) {
                // Refused by the server: the code on the watch takes the first line again.
                if (pasted[2] && link == LINK_CODE && code != null) {
                    return [code, pasted[0] + " no"];
                }
                return [pasted[0], pasted[1]];
            }
        }
        if (link == LINK_CODE && code != null) {
            return [code, null];
        }
        if (timer == Activity.TIMER_STATE_OFF && pairing != null) {
            var bound = pairing.binding();
            if (bound != null) {
                var product = PLUGIN_SERVER.equals(bound["origin"]) ? "Plugin" : "Full";
                var pasted = PhonePairing.setting();
                if (pasted != null && pasted.equals(Application.Storage.getValue("phoneSeenCode"))) {
                    var result = Application.Storage.getValue("phoneResult");
                    if ("no".equals(result)) { return [product, "Code refused"]; }
                    if (result instanceof Lang.Number) { return [product, "Switch pending"]; }
                }
                var account = bound["account"];
                if (account == null) { return [product, null]; }
                var lines = RunMath.accountLines(account);
                return [product + " " + lines[0], lines[1]];
            }
        }
        return null;
    }

    // Beside the trail: three dots while a code is asked for, a link icon for a paired account
    // with no address, and a crossed-out link when pairing is resting or failing, or when
    // uploads have failed for 30 seconds during the run. Nothing while the code is switched off.
    private function drawLink(p as Painter) as Void {
        if (link == LINK_CONNECTING) {
            Face.waiting(p, 316, 352, (clock() / 1000).toNumber());
        } else if (link == LINK_READY && timer == Activity.TIMER_STATE_OFF) {
            if (pairing.account() == null) {
                Face.link(p, 227, 430, false);
            }
        } else if (link == LINK_RETRY || link == LINK_NONE || link == LINK_FAILING || link == LINK_BROKEN) {
            Face.link(p, 360, 322, true);
        }
    }

    // A slot smaller than the page: heart rate and the zone, with the mascot when it fits.
    private function compact(dc as Graphics.Dc) as Void {
        var w = dc.getWidth();
        var h = dc.getHeight();
        var zone = RunMath.zoneFor(hr, zones);
        var screen = System.getDeviceSettings().screenWidth;
        var spriteW = (screen * 0.2521).toNumber();
        var spriteH = (spriteW * 136 / 159).toNumber();
        var left = 0;
        if (h >= spriteH && w >= spriteW * 2) {
            var ticks = clock();
            dc.drawBitmap(w / 2 - spriteW - 4, (h - spriteH) / 2, bitmap(spriteFor(ticks)));
            left = w / 2;
        }
        var value = (hr == null) ? "--" : hr.format("%d");
        var fonts = [Graphics.FONT_NUMBER_HOT, Graphics.FONT_NUMBER_MEDIUM, Graphics.FONT_NUMBER_MILD, Graphics.FONT_MEDIUM];
        var font = fonts[fonts.size() - 1];
        for (var i = 0; i < fonts.size(); i += 1) {
            if (dc.getFontHeight(fonts[i]) <= h * 0.7 && dc.getTextWidthInPixels(value, fonts[i]) <= (w - left) * 0.8) {
                font = fonts[i];
                break;
            }
        }
        var cx = left + (w - left) / 2;
        dc.setColor(Ink.CREAM, Graphics.COLOR_TRANSPARENT);
        dc.drawText(cx, h / 2, font, value, Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
        var seg = (w - left) / 8;
        var top = h / 2 + dc.getFontHeight(font) / 2;
        if (top + 6 > h) {
            top = h - 6;
        }
        for (var i = 0; i < 5; i += 1) {
            var lit = zone != null && zone == i + 1;
            dc.setColor(lit ? Ink.ZONE[i] : Ink.ZONE_DIM[i], Graphics.COLOR_TRANSPARENT);
            dc.fillRectangle(cx - seg * 5 / 2 + i * seg + 1, top, seg - 2, lit ? 6 : 4);
        }
    }

    // The cyclops itself, one look whatever the heart rate: sitting through a pause, cheering
    // a km or the last workout step, standing still, walking or running.
    private function spriteFor(ticks) {
        if (timer == Activity.TIMER_STATE_PAUSED || timer == Activity.TIMER_STATE_STOPPED) {
            return Rez.Drawables.Sit;
        }
        if (ticks < cheerUntil || ticks < doneUntil) {
            return Rez.Drawables.Cheer;
        }
        if (!moving) {
            return Rez.Drawables.Stand;
        }
        if (walking) {
            return (frame % 2 == 0) ? Rez.Drawables.Walk0 : Rez.Drawables.Walk1;
        }
        return [Rez.Drawables.RunP0, Rez.Drawables.RunP1, Rez.Drawables.RunP2, Rez.Drawables.RunP3][frame % 4];
    }

    // A speed form's frame: 1 the scooter, 2 the box car, 3 the cape.
    private function rideSprite(level) {
        var frames = [[Rez.Drawables.Scooter0, Rez.Drawables.Scooter1], [Rez.Drawables.Boxcar0, Rez.Drawables.Boxcar1],
                      [Rez.Drawables.Cape0, Rez.Drawables.Cape1]];
        return frames[level - 1][frame % 2];
    }

    // The scene of a level: 0 the trail, 1 the street, 2 the road, 3 the stars.
    private function scene(p as Painter, level, g) as Void {
        if (level == 1) {
            Scene.street(p, g);
        } else if (level == 2) {
            Scene.road(p, g);
        } else if (level == 3) {
            Scene.space(p, g);
        } else {
            Scene.trail(p, g);
        }
    }

    // Bitmaps load into the graphics pool on first use and stay referenced here.
    function bitmap(id) {
        var found = sprites[id];
        if (found == null) {
            found = WatchUi.loadResource(id);
            sprites[id] = found;
        }
        return found;
    }

    // ---------------- read by the on-device tests ----------------

    function completedStepCount() { return completedSteps; }
    function linkState() { return link; }
    function setPlannedSteps(value) as Void { plannedSteps = value; }
    function rideLevel() { return ride.level; }
    function riding() { return rides(ride.level); }
    function stoppedResult() { return stopped; }

    // "done" while the check for the last planned step shows, "stamp" for any other
    // completed step, or null.
    function celebration(ticks) {
        if (ticks < doneUntil) {
            return "done";
        }
        return (ticks < stampUntil) ? "stamp" : null;
    }

    // ---------------- workout and timer callbacks ----------------

    // Count Garmin notifications, not a guessed index into a training plan.
    function onWorkoutStarted() as Void {
        stepMs = measuredMs == null ? 0 : measuredMs;
        stepMetres = measuredMetres == null ? 0.0 : measuredMetres;
        completedSteps = 0;
    }

    function onWorkoutStepComplete() as Void {
        stepMs = measuredMs;
        stepMetres = measuredMetres;
        completedSteps += 1;
        recap.lap();
        var ticks = clock();
        // Exactly the planned count: a longer workout that is not today's Coach run would
        // otherwise show the check again on every later step.
        if (plannedSteps != null && completedSteps == plannedSteps) {
            doneUntil = ticks + 10000;
        } else {
            stampUntil = ticks + 5000;
        }
    }

    function onTimerLap() as Void {
        recap.lap();
    }

    function onTimerStart() as Void {
        // Garmin also sends this when the field loads mid-run. Only workout
        // start and step completion give us a countdown baseline.
        stopped = null;
        observedStart = Time.now().value();
        allowRunning = true;
        readZones();
    }
    function onTimerResume() as Void {
        stopped = null;
        allowRunning = true;
    }
    // The stop button, not Auto Pause: the run may be over, so the page turns to its recap. It
    // stays through saving, until the timer starts again.
    function onTimerStop() as Void {
        pause();
        show(recap.stopped(summaryMs, summaryDistance, meanHeart, meanCadence, unit, indoor));
    }

    function show(result) as Void {
        stopped = result;
        stoppedAt = clock();
    }

    function onTimerPause() as Void { pause(); }
    function onTimerReset() as Void { finish(); }

    private function pause() as Void {
        allowRunning = false;
        if (upload != null && matchesUpload(pairing.binding())) {
            upload.changeTo("paused", Time.now().value(), System.getTimer());
        }
    }

    function finish() as Void {
        var result = indoor ? null : recap.result();
        indoor = false;
        summaryMs = null;
        summaryDistance = null;
        meanHeart = null;
        meanCadence = null;
        stepMs = null;
        stepMetres = null;
        measuredMs = null;
        measuredMetres = null;
        if (result != null) {
            RunLog.save(result, Time.now().value());
        }
        recap.reset();
        observedStart = null;
        activeRun = false;
        switchedDuringRun = false;
        completedSteps = 0;
        plannedSteps = null;
        passed = 0;
        counting = false;
        frame = 0;
        cheerUntil = 0;
        stampUntil = 0;
        doneUntil = 0;
        cadence.reset();
        ride.reset();
        still = 0;
        ranFor = 0;
        onFoot = true;
        repeats = false;
        allowRunning = false;
        if (upload != null && matchesUpload(pairing.binding())) {
            upload.changeTo("ended", Time.now().value(), System.getTimer());
        }
    }
}
