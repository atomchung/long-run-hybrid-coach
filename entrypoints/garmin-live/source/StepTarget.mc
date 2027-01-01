import Toybox.Activity;
import Toybox.Lang;

// The heart-rate or pace range the current workout step asks for, which the top arc shows in
// place of the heart-rate zones. Nothing here draws, so the on-device tests can check it.
module StepTarget {
    enum {
        HEART_RATE,
        SPEED
    }

    // Pick the active or recovery part for both the target arc and the countdown.
    function part(info) {
        if (info == null || info.step == null) {
            return null;
        }
        var step = info.step;
        if (step instanceof Activity.WorkoutIntervalStep) {
            var resting = info.intensity == Activity.WORKOUT_INTENSITY_REST || info.intensity == Activity.WORKOUT_INTENSITY_RECOVERY;
            step = resting ? step.restStep : step.activeStep;
            if (step == null) {
                return null;
            }
        }
        return step;
    }

    // [HEART_RATE or SPEED, low, high] in bpm or metres per second, or null.
    function read(info, zones) {
        var step = part(info);
        if (step == null) { return null; }
        return range(step.targetType, step.targetValueLow, step.targetValueHigh, zones);
    }

    // Garmin does not document the units, so this accepts each form seen in the field: heart
    // rate as bpm, as bpm + 100 (the FIT file's own coding) or, up to 100, as a percentage of
    // the maximum; speed as m/s or mm/s. Anything else is no target, never a guess.
    function range(type, low, high, zones) {
        if (low == null || high == null || low <= 0 || high <= low) {
            return null;
        }
        if (type == Activity.WORKOUT_STEP_TARGET_HEART_RATE || type == Activity.WORKOUT_STEP_TARGET_HEART_RATE_LAP) {
            var max = (zones instanceof Lang.Array && zones.size() >= 6 && zones[5] != null) ? zones[5] : 200;
            if (high <= 100) {
                low = low * max / 100;
                high = high * max / 100;
            } else if (high > max + 10) {
                low = low > 100 ? low - 100 : low * max / 100;
                high -= 100;
            }
            return (low >= 40 && high <= 230 && high > low) ? [HEART_RATE, low.toFloat(), high.toFloat()] : null;
        }
        if (type == Activity.WORKOUT_STEP_TARGET_SPEED || type == Activity.WORKOUT_STEP_TARGET_SPEED_LAP) {
            var scale = high > 100 ? 1000.0 : 1.0;
            low = low / scale;
            high = high / scale;
            return high <= 12 ? [SPEED, low.toFloat(), high.toFloat()] : null;
        }
        return null;
    }

    // Where value sits on the arc, 0 to 1: the target fills the middle third, and each side
    // third is as wide as the target or, for a narrow one, 12 bpm or 12% of the speed.
    function place(target as Lang.Array, value) {
        var low = target[1];
        var high = target[2];
        var side = high - low;
        var least = target[0] == HEART_RATE ? 12.0 : low * 0.12;
        if (side < least) {
            side = least;
        }
        var at;
        if (value < low) {
            at = 1.0 / 3 - (low - value) / side / 3;
        } else if (value > high) {
            at = 2.0 / 3 + (value - high) / side / 3;
        } else {
            at = 1.0 / 3 + (value - low) / (high - low) / 3;
        }
        return at < 0 ? 0.0 : (at > 1 ? 1.0 : at);
    }
}
