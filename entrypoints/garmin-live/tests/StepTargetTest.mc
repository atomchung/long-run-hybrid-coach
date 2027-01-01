import Toybox.Activity;
import Toybox.Lang;
import Toybox.Test;

const ZONES = [95, 114, 133, 152, 171, 190];

function isRange(found, low, high) {
    return found != null && (found[1] - low).abs() < 0.01 && (found[2] - high).abs() < 0.01;
}

(:test)
function heartRateTargetsReadInEveryFormGarminUses(logger) {
    var type = Activity.WORKOUT_STEP_TARGET_HEART_RATE;
    Test.assert(isRange(StepTarget.range(type, 125, 140, ZONES), 125, 140));
    Test.assert(isRange(StepTarget.range(type, 225, 240, ZONES), 125, 140));
    Test.assert(isRange(StepTarget.range(type, 195, 240, ZONES), 95, 140));
    Test.assert(isRange(StepTarget.range(type, 60, 70, ZONES), 114, 133));
    return true;
}

(:test)
function speedTargetsReadInMetresOrMillimetresPerSecond(logger) {
    var type = Activity.WORKOUT_STEP_TARGET_SPEED;
    Test.assert(isRange(StepTarget.range(type, 2.5, 2.8, ZONES), 2.5, 2.8));
    Test.assert(isRange(StepTarget.range(type, 2500, 2800, ZONES), 2.5, 2.8));
    return true;
}

(:test)
function anythingElseIsNoTarget(logger) {
    var heart = Activity.WORKOUT_STEP_TARGET_HEART_RATE;
    Test.assert(StepTarget.read(null, ZONES) == null);
    Test.assert(StepTarget.range(heart, null, 140, ZONES) == null);
    Test.assert(StepTarget.range(heart, 0, 0, ZONES) == null); // a zone number, given without its range
    Test.assert(StepTarget.range(Activity.WORKOUT_STEP_TARGET_OPEN, 1, 2, ZONES) == null);
    Test.assert(StepTarget.range(Activity.WORKOUT_STEP_TARGET_CADENCE, 80, 90, ZONES) == null);
    return true;
}

(:test)
function theTargetFillsTheMiddleThird(logger) {
    var target = [StepTarget.HEART_RATE, 120.0, 140.0];
    Test.assert((StepTarget.place(target, 130) - 0.5).abs() < 0.01);
    Test.assert((StepTarget.place(target, 120) - 0.333).abs() < 0.01);
    Test.assert(StepTarget.place(target, 119) < 0.333 && StepTarget.place(target, 141) > 0.666);
    Test.assert(StepTarget.place(target, 60) == 0 && StepTarget.place(target, 200) == 1);
    return true;
}
