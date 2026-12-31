import Toybox.Activity;
import Toybox.Application;
import Toybox.Lang;
import Toybox.Test;

function warmed() as RunRecap {
    var run = new RunRecap(1000.0);
    run.add(300, 3.5, 100, 80, false, 0.0);
    return run;
}

// `minutes` at one set of readings, a minute at a time in ten-second steps.
function hold(run as RunRecap, minutes, speed, hr, cadence) as Void {
    for (var i = 0; i < minutes * 6; i += 1) {
        run.add(10, speed, hr, cadence, false, 0.0);
    }
}

function verdictOf(run as RunRecap) { return run.result()["verdict"]; }

(:test)
function aSlowerSecondHalfAtTheSameEffortIsAFastStart(logger) {
    var run = warmed();
    hold(run, 15, 2.36, 136, 78);
    hold(run, 15, 2.17, 140, 77);
    var result = run.result();
    Test.assert(result["verdict"] == RunRecap.FAST_START && result["advice"] == RunRecap.START_AT);
    Test.assert(run.pace(result["a"][0]).equals("7:04") && run.pace(result["b"][0]).equals("7:41"));
    Test.assert(run.target(result["pace"]).equals("7:20"));
    return true;
}

// Slowing down with the heart rate, or up a hill, can be the plan: an observation, no advice.
(:test)
function anEasierOrHillierSecondHalfGetsNoAdvice(logger) {
    var eased = warmed();
    hold(eased, 15, 2.36, 140, 78);
    hold(eased, 15, 2.17, 130, 77);
    Test.assert(verdictOf(eased) == RunRecap.SLOWER_LATE && eased.result()["advice"] == null);
    var hill = warmed();
    hold(hill, 15, 2.36, 136, 78);
    for (var i = 1; i <= 90; i += 1) {
        hill.add(10, 2.17, 142, 77, false, i * 0.5);
    }
    Test.assert(verdictOf(hill) == RunRecap.SLOWER_LATE && hill.result()["advice"] == null);
    return true;
}

(:test)
function theSamePaceWithARisingHeartRateGotHarder(logger) {
    var run = warmed();
    hold(run, 25, 2.23, 140, 77);
    hold(run, 25, 2.21, 149, 77);
    Test.assert(verdictOf(run) == RunRecap.HARDER_LATE && run.result()["advice"] == RunRecap.START_SLOWER);
    return true;
}

(:test)
function anEvenRunIsSteadyAndWithoutAHeartRateGetsNoAdvice(logger) {
    var run = warmed();
    hold(run, 30, 2.2, 135, 77);
    Test.assert(verdictOf(run) == RunRecap.STEADY && run.result()["advice"] == RunRecap.SAME_AGAIN);
    var blind = warmed();
    hold(blind, 30, 2.2, null, 77);
    Test.assert(verdictOf(blind) == RunRecap.STEADY && blind.result()["advice"] == null);
    Test.assert(blind.result()["a"][1] == null);
    return true;
}

// Five minutes of walking home must not turn an even run into a fast start.
(:test)
function walkingAndStopsBelongToNeitherHalf(logger) {
    var run = warmed();
    hold(run, 15, 2.2, 135, 77);
    hold(run, 2, 0.0, 110, 0);
    hold(run, 15, 2.2, 136, 77);
    hold(run, 5, 1.5, 112, 58);
    var result = run.result();
    Test.assert(result["verdict"] == RunRecap.STEADY);
    Test.assert((result["a"][0] - 2.2).abs() < 0.01 && (result["b"][0] - 2.2).abs() < 0.01);
    return true;
}

(:test)
function aRunThatTurnsIntoAWalkSaysSo(logger) {
    var run = new RunRecap(1000.0);
    hold(run, 16, 2.1, 130, 76);
    hold(run, 18, 1.5, 95, 57);
    var result = run.result();
    Test.assert(result["verdict"] == RunRecap.WALKED_LATE && result["advice"] == null);
    Test.assert(result["run"] == 960 && result["walk"] == 1080);
    var mixed = new RunRecap(1000.0);
    for (var i = 0; i < 6; i += 1) {
        hold(mixed, 3, 2.1, 130, 76);
        hold(mixed, 2, 1.5, 110, 57);
    }
    Test.assert(verdictOf(mixed) == RunRecap.RUN_WALK);
    return true;
}

(:test)
function aShortRunHasNoRecap(logger) {
    var run = new RunRecap(1000.0);
    Test.assert(run.result() == null);
    hold(run, 12, 2.2, 130, 77);
    Test.assert(run.result() == null);
    return true;
}

function reps(speeds as Lang.Array, secs as Lang.Array) as RunRecap {
    var run = new RunRecap(1000.0);
    run.add(600, 2.15, 125, 75, false, 0.0);
    run.lap();
    for (var i = 0; i < speeds.size(); i += 1) {
        run.add(secs[i], speeds[i], 155, 82, false, 0.0);
        run.lap();
        run.lap(); // the workout step and the lap it makes both arrive
        run.add(180, 1.9, 138, 68, false, 0.0);
        run.lap();
    }
    run.add(300, 2.0, 128, 70, false, 0.0);
    return run;
}

(:test)
function repsAreFoundAndComparedWithTheirMiddle(logger) {
    var three = [180, 180, 180, 180];
    var run = reps([3.171, 3.226, 3.225, 3.286], three);
    var result = run.result();
    Test.assert(result["reps"].size() == 4);
    Test.assert(result["verdict"] == RunRecap.REPS_FASTER && run.target(result["pace"]).equals("5:10"));
    run = reps([3.428, 3.088, 3.262, 3.259, 3.345], [120, 120, 120, 120, 120]);
    Test.assert(verdictOf(run) == RunRecap.REPS_FIRST_FAST && run.target(run.result()["pace"]).equals("5:05"));
    run = reps([3.25, 3.25, 3.25, 3.05], three);
    Test.assert(verdictOf(run) == RunRecap.REPS_FADED && run.result()["advice"] == null);
    Test.assert(verdictOf(reps([3.2, 3.22, 3.2, 3.21], three)) == RunRecap.REPS_EVEN);
    Test.assert(verdictOf(reps([3.2, 3.4, 3.0, 3.2], three)) == RunRecap.REPS_UNEVEN);
    run = reps([3.4, 3.2, 3.0, 3.2, 3.4], [60, 120, 240, 120, 60]);
    Test.assert(verdictOf(run) == RunRecap.REPS_MIXED && run.result()["advice"] == null);
    return true;
}

(:test)
function kilometreLapsOfASteadyRunAreNotReps(logger) {
    var run = warmed();
    for (var i = 0; i < 6; i += 1) {
        run.add(420, 2.2 + 0.1 * (i % 2), 135, 77, false, 0.0);
        run.lap();
    }
    Test.assert(run.result()["reps"] == null);
    return true;
}

// Ten hours in the bins of a short run keep every second and the same averages.
(:test)
function aLongRunFoldsItsBinsWithoutLosingTime(logger) {
    var run = warmed();
    hold(run, 300, 2.2, 135, 77);
    hold(run, 300, 2.2, 137, 77);
    var result = run.result();
    Test.assert(result["secs"] == 36300 && result["line"].size() <= RunRecap.BINS);
    Test.assert((result["a"][0] - 2.2).abs() < 0.01 && result["verdict"] == RunRecap.STEADY);
    return true;
}

(:test)
function aFinishedRunIsKeptOnTheWatchUpToTheLimit(logger) {
    Application.Storage.deleteValue(RunLog.KEY);
    var run = reps([3.171, 3.226, 3.225, 3.286], [180, 180, 180, 180]);
    for (var i = 0; i < RunLog.KEEP + 2; i += 1) {
        RunLog.save(run.result(), 1000 + i);
    }
    var log = Application.Storage.getValue(RunLog.KEY);
    Test.assert(log.size() == RunLog.KEEP && log[0][0] == 1002);
    Test.assert(log[0][1] == RunRecap.REPS_FASTER && log[0].size() == 9);
    Application.Storage.deleteValue(RunLog.KEY);
    return true;
}

// The stop button opens the recap; Auto Pause does not, and running on closes it.
(:test)
function onlyTheStopButtonOpensTheRecap(logger) {
    clearPhonePairing();
    Application.Storage.deleteValue(RunLog.KEY);
    var field = new PairedField();
    for (var i = 0; i < 800; i += 1) {
        second(field, Activity.TIMER_STATE_ON, 2.5, 84);
    }
    field.onTimerPause();
    Test.assert(field.stoppedResult() == null);
    field.onTimerResume();
    field.onTimerStop();
    Test.assert(field.stoppedResult() != null);
    field.onTimerStart();
    Test.assert(field.stoppedResult() == null);
    field.onTimerStop();
    field.onTimerReset();
    Test.assert(field.stoppedResult() != null); // still there while the run is being saved
    Test.assert(Application.Storage.getValue(RunLog.KEY).size() == 1);
    field.finish();
    Test.assert(Application.Storage.getValue(RunLog.KEY).size() == 1);
    Application.Storage.deleteValue(RunLog.KEY);
    clearPhonePairing();
    return true;
}

class IndoorTestField extends PairedField {
    var indoors = true;
    function initialize() { PairedField.initialize(); }
    function indoorProfile(profile) { return indoors; }
}

(:test)
function treadmillStopsWithoutRecapOrHistory(logger) {
    clearPhonePairing();
    Application.Storage.deleteValue(RunLog.KEY);
    var field = new IndoorTestField();
    var info = new Activity.Info();
    info.timerState = Activity.TIMER_STATE_ON;
    info.currentSpeed = 2.5;
    info.currentCadence = 84;
    for (var i = 0; i < 1000; i += 1) {
        info.currentHeartRate = i < 650 ? 130 : 150;
        info.timerTime = i * 1000;
        info.elapsedDistance = i * 2.5;
        field.compute(info);
    }
    field.indoors = false;
    field.onTimerStop();
    Test.assert(field.stoppedResult() == null);
    field.onTimerReset();
    Test.assert(Application.Storage.getValue(RunLog.KEY) == null);
    field.onTimerStart();
    for (var j = 0; j < 800; j += 1) { second(field, Activity.TIMER_STATE_ON, 2.5, 84); }
    field.onTimerStop();
    Test.assert(field.stoppedResult() != null);
    clearPhonePairing();
    return true;
}

(:test)
function noClimbIsNotFlat(logger) {
    var run = warmed();
    for (var i = 0; i < 180; i += 1) {
        run.add(10, 2.5, i < 90 ? 130 : 150, 84, false, null);
    }
    Test.assert(verdictOf(run) == RunRecap.HARDER_LATE && run.result()["advice"] == null);
    return true;
}

(:test)
function indoorAndStepProgress(logger) {
    Test.assert(StepProgress.indoor(Activity.SUB_SPORT_TREADMILL));
    Test.assert(StepProgress.indoor(Activity.SUB_SPORT_INDOOR_RUNNING));
    Test.assert(!StepProgress.indoor(null));
    var time = Activity.WORKOUT_STEP_DURATION_TIME;
    var distance = Activity.WORKOUT_STEP_DURATION_DISTANCE;
    Test.assert(StepProgress.remaining(time, 120, 20000, 51000, null, null, 1000.0).equals("1:29"));
    Test.assert(StepProgress.remaining(distance, 400, null, null, 200.0, 300.5, 1000.0).equals("300m"));
    Test.assert(StepProgress.remaining(distance, 400, null, null, 200.0, 600.0, 1000.0) == null);
    Test.assert(StepProgress.remaining(time, 60, null, 1000, null, null, 1000.0) == null);
    Test.assert(StepProgress.label(distance, 1609, 1609.344).equals("1.00mi"));
    Test.assert(StepProgress.label(-1, 60, 1000.0) == null);
    return true;
}

class ProgressTestStep {
    var durationType;
    var durationValue;
    function initialize(kind, value) {
        durationType = kind;
        durationValue = value;
    }
}

(:test)
function stepProgressUsesActivityTimerAndStepBoundaries(logger) {
    clearPhonePairing();
    var field = new PairedField();
    var timed = new ProgressTestStep(Activity.WORKOUT_STEP_DURATION_TIME, 120);
    var info = new Activity.Info();
    info.timerTime = 60000;
    info.elapsedDistance = 200.0;
    info.timerState = Activity.TIMER_STATE_ON;
    field.compute(info);
    Test.assert(field.progressFor(timed, null) == null); // opened mid-step
    field.onWorkoutStarted();
    info.timerTime = 80000;
    field.compute(info);
    var progress = field.progressFor(timed, timed);
    Test.assert(progress[0].equals("1:40") && progress[1].equals("2:00"));
    field.onTimerPause();
    field.onTimerResume();
    field.compute(info);
    Test.assert(field.progressFor(timed, null)[0].equals("1:40"));
    field.onWorkoutStepComplete();
    info.timerTime = 85000;
    field.compute(info);
    Test.assert(field.progressFor(timed, null)[0].equals("1:55"));
    field.finish();
    Test.assert(field.progressFor(timed, null) == null);
    clearPhonePairing();
    return true;
}
