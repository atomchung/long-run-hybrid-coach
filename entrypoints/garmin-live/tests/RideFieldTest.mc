import Toybox.Activity;
import Toybox.Lang;
import Toybox.Test;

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
