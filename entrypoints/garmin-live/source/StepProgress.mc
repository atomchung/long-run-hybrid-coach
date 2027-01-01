import Toybox.Activity;
import Toybox.Math;

module StepProgress {
    function indoor(subSport) {
        return subSport == Activity.SUB_SPORT_TREADMILL || subSport == Activity.SUB_SPORT_INDOOR_RUNNING;
    }

    // WorkoutStep uses seconds or metres. The activity timer excludes pauses.
    function remaining(kind, goal, startMs, nowMs, startM, nowM, unit) {
        if (goal == null) { return null; }
        if (kind == Activity.WORKOUT_STEP_DURATION_TIME && startMs != null && nowMs != null && nowMs >= startMs) {
            return label(kind, goal - (nowMs - startMs) / 1000, unit);
        }
        if (kind == Activity.WORKOUT_STEP_DURATION_DISTANCE && startM != null && nowM != null && nowM >= startM) {
            return label(kind, Math.ceil(goal - (nowM - startM)).toNumber(), unit);
        }
        return null;
    }

    function label(kind, value, unit) {
        if (value == null || value <= 0) { return null; }
        if (kind == Activity.WORKOUT_STEP_DURATION_TIME && value < 36000) {
            return RunMath.clock(value * 1000);
        }
        if (kind == Activity.WORKOUT_STEP_DURATION_DISTANCE && value < 100000) {
            if (unit > 1000) {
                return value < 16 ? "<.01mi" : (value / unit).format("%.2f") + "mi";
            }
            return value < 1000 ? value.format("%d") + "m" : (value / unit).format("%.2f") + "km";
        }
        return null;
    }
}
