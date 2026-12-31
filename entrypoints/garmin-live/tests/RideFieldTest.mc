import Toybox.Activity;
import Toybox.Lang;
import Toybox.Test;
import Toybox.System;

// The field with a quick ride: a one-second average, a six-second hold, the median fixed.
class RideField extends PairedField {
    function initialize() {
        PairedField.initialize();
    }
    function newRide() { return new FixedRide(1, 5, 6); }
    function fastStep() { return true; }
}

function second(field as LiveCoachField, state, speed, cadence) as Void {
    var info = new Activity.Info();
    info.timerState = state;
    info.currentSpeed = speed;
    info.currentCadence = cadence;
    info.currentHeartRate = 140;
    info.timerTime = 60000;
    info.elapsedDistance = 100.0;
    field.compute(info);
}

// Thirty seconds of running set the cadence median the walking rule needs, then a fast
// minute puts the field on the scooter or above.
function fastField() as RideField {
    var field = new RideField();
    for (var i = 0; i < 30; i += 1) {
        second(field, Activity.TIMER_STATE_ON, 2.5, 84);
    }
    for (var i = 0; i < 8; i += 1) {
        second(field, Activity.TIMER_STATE_ON, 3.2, 88);
    }
    return field;
}

(:test)
function walkingEndsAFormAtOnce(logger) {
    clearPhonePairing();
    var field = fastField();
    Test.assert(field.rideLevel() >= 1);
    second(field, Activity.TIMER_STATE_ON, 1.4, 50);
    Test.assert(field.rideLevel() == 0);
    clearPhonePairing();
    return true;
}

(:test)
function twoSecondsWithoutASpeedKeepTheFormThreeEndIt(logger) {
    clearPhonePairing();
    var field = fastField();
    var level = field.rideLevel();
    Test.assert(level >= 1);
    second(field, Activity.TIMER_STATE_ON, null, null);
    second(field, Activity.TIMER_STATE_ON, null, null);
    Test.assert(field.rideLevel() == level);
    second(field, Activity.TIMER_STATE_ON, null, null);
    Test.assert(field.rideLevel() == 0);
    clearPhonePairing();
    return true;
}

(:test)
function aPauseEndsAFormAtOnce(logger) {
    clearPhonePairing();
    var field = fastField();
    Test.assert(field.rideLevel() >= 1);
    second(field, Activity.TIMER_STATE_PAUSED, 0.0, null);
    Test.assert(field.rideLevel() == 0);
    clearPhonePairing();
    return true;
}

// A run without a workout, a second at a time at metres run so far, on a clock of its own.
class TourField extends PairedField {
    var ticks = 0;
    var repeat = false;
    var lap = 1000.0;
    function initialize() {
        PairedField.initialize();
        if (System.getDeviceSettings().distanceUnits == System.UNIT_STATUTE) {
            lap = 1609.344;
        }
    }
    function clock() { return ticks; }
    function fastStep() { return repeat; }
}

function tour(field as TourField, metres, speed, cadence, seconds) as Void {
    for (var i = 0; i < seconds; i += 1) {
        var info = new Activity.Info();
        info.timerState = speed == null ? Activity.TIMER_STATE_PAUSED : Activity.TIMER_STATE_ON;
        info.currentSpeed = speed;
        info.currentCadence = cadence;
        info.currentHeartRate = 140;
        info.timerTime = 60000;
        info.elapsedDistance = metres;
        field.ticks += 1000;
        field.compute(info);
    }
}

(:test)
function aRunWithoutRepeatsChangesPlaceEachKilometreOrMile(logger) {
    clearPhonePairing();
    var field = new TourField();
    tour(field, 10.0, 2.5, 84, 60);
    tour(field, field.lap - 100.0, 4.0, 90, 60); // faster than before, yet no form for speed
    Test.assert(field.rideLevel() == 0);
    tour(field, field.lap + 1.0, 2.5, 84, 20);
    Test.assert(field.rideLevel() == 0); // the flag is still on the page
    tour(field, field.lap + 12.0, 2.5, 84, 1);
    Test.assert(field.rideLevel() == 1 && field.riding());
    tour(field, 2 * field.lap + 12.0, 2.5, 84, 4);
    Test.assert(field.rideLevel() == 1 && !field.riding()); // off the scooter, still cheering
    tour(field, 2 * field.lap + 12.0, 2.5, 84, 4);
    Test.assert(field.rideLevel() == 2 && field.riding());
    tour(field, 3 * field.lap + 12.0, 2.5, 84, 8);
    Test.assert(field.rideLevel() == 3);
    tour(field, 4 * field.lap + 12.0, 2.5, 84, 8);
    Test.assert(field.rideLevel() == 0); // the trail again after the stars
    field.finish();
    clearPhonePairing();
    return true;
}

(:test)
function walkingOrAPauseKeepsThePlaceButGetsOff(logger) {
    clearPhonePairing();
    var field = new TourField();
    tour(field, 10.0, 2.5, 84, 60);
    tour(field, field.lap + 12.0, 2.5, 84, 8);
    Test.assert(field.rideLevel() == 1 && field.riding());
    tour(field, field.lap + 15.0, 1.4, 50, 2);
    Test.assert(field.riding()); // two seconds of walking are not yet a walk
    tour(field, field.lap + 15.0, 1.4, 50, 1);
    Test.assert(field.rideLevel() == 1 && !field.riding());
    tour(field, field.lap + 20.0, 2.5, 84, 3);
    Test.assert(field.riding());
    tour(field, field.lap + 20.0, null, null, 1);
    Test.assert(field.rideLevel() == 1 && !field.riding());
    field.finish();
    clearPhonePairing();
    return true;
}

(:test)
function repeatsTurnTheTourOff(logger) {
    clearPhonePairing();
    var field = new TourField();
    tour(field, 10.0, 2.5, 84, 60);
    tour(field, field.lap + 12.0, 2.5, 84, 8);
    Test.assert(field.rideLevel() == 1);
    field.repeat = true;
    tour(field, field.lap + 20.0, 2.5, 84, 1);
    Test.assert(field.rideLevel() == 0);
    field.repeat = false; // the recovery after it is still part of the interval session
    tour(field, 2 * field.lap + 12.0, 2.5, 84, 30);
    Test.assert(field.rideLevel() == 0);
    field.finish();
    clearPhonePairing();
    return true;
}

(:test)
function aRepeatInterruptsTheFirstSecondOfASceneChange(logger) {
    clearPhonePairing();
    var field = new TourField();
    tour(field, 10.0, 2.5, 84, 60);
    tour(field, field.lap + 1.0, 2.5, 84, 6);
    tour(field, field.lap + 12.0, 2.5, 84, 1);
    Test.assert(field.rideLevel() == 1);
    field.repeat = true;
    tour(field, field.lap + 15.0, 2.5, 84, 1);
    Test.assert(field.rideLevel() == 0 && !field.riding());
    field.finish();
    clearPhonePairing();
    return true;
}

(:test)
function cancelledIntervalBeforeStartDoesNotDisableTour(logger) {
    clearPhonePairing();
    var field = new TourField();
    var info = new Activity.Info();
    info.timerState = Activity.TIMER_STATE_OFF;
    field.repeat = true;
    field.compute(info);
    field.repeat = false;
    field.onTimerStart();
    tour(field, 10.0, 2.5, 84, 8);
    tour(field, field.lap + 12.0, 2.5, 84, 8);
    Test.assert(field.rideLevel() == 1);
    field.finish();
    clearPhonePairing();
    return true;
}
