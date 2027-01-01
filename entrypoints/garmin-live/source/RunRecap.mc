import Toybox.Application;
import Toybox.Lang;

// What the run so far shows, and one thing to do next time, worked out on the watch from this
// run alone. Nothing here draws, so the on-device tests can check it.
//
// A verdict is an observation the readings support. Advice comes only with the verdicts whose
// next step follows from the same numbers; for the others `advice` is null, and the page shows
// the observation by itself. The thresholds are first settings, not training science.
//
// Every timer second goes into one of BINS equal bins, which double in length when the run
// outgrows them, so an ultra takes the memory of a short run.
class RunRecap {
    static const BINS = 60;
    static const FIRST_WIDTH = 10;
    // The first five minutes are a warm-up: heart rate is still rising, so no half counts them.
    static const WARM_UP = 300;
    static const MIN_RUNNING = 480;
    // Below this one-leg cadence nobody is running. CadenceMedian alone loses the walk once it
    // takes up more than half the run, because the median is then a walking one.
    static const WALK_CADENCE = 65;
    static const PACE_CHANGE = 0.035;
    static const HARDER_BPM = 7;
    static const WALK_SHARE = 0.35;
    // Climb per kilometre by which two halves may differ and still be compared.
    static const CLIMB_GAP = 10.0;
    static const MAX_SEGMENTS = 60;

    enum {
        FAST_START,
        HARDER_LATE,
        STEADY,
        FASTER_LATE,
        SLOWER_LATE,
        WALKED_LATE,
        RUN_WALK,
        REPS_FASTER,
        REPS_FIRST_FAST,
        REPS_FADED,
        REPS_EVEN,
        REPS_UNEVEN,
        REPS_MIXED
    }

    // Advice kinds: start at a pace, start slower by SLOWER_BY seconds, first rep at a pace,
    // the same again.
    enum {
        START_AT,
        START_SLOWER,
        FIRST_REP_AT,
        SAME_AGAIN
    }
    static const SLOWER_BY = 10;

    private var paceUnit;
    private var width = FIRST_WIDTH;
    private var secs = 0;
    private var walked = 0;
    // Per bin: running seconds, metres while running, heart-rate sum and count, metres climbed,
    // walking seconds.
    private var run as Lang.Array;
    private var dist as Lang.Array;
    private var beats as Lang.Array;
    private var beatSecs as Lang.Array;
    private var climb as Lang.Array;
    private var walk as Lang.Array;
    private var lastAscent = null;
    private var climbKnown = true;
    // Closed laps and workout steps as [seconds, metres], and the open one.
    private var segments as Lang.Array = [];
    private var segSecs = 0;
    private var segMetres = 0.0;

    function initialize(unitMetres) {
        paceUnit = unitMetres;
        run = new [BINS];
        dist = new [BINS];
        beats = new [BINS];
        beatSecs = new [BINS];
        climb = new [BINS];
        walk = new [BINS];
        reset();
    }

    function reset() as Void {
        width = FIRST_WIDTH;
        secs = 0;
        walked = 0;
        lastAscent = null;
        climbKnown = true;
        segments = [];
        segSecs = 0;
        segMetres = 0.0;
        clear(0);
    }

    private function clear(start) as Void {
        for (var i = start; i < BINS; i += 1) {
            run[i] = 0;
            dist[i] = 0.0;
            beats[i] = 0;
            beatSecs[i] = 0;
            climb[i] = 0.0;
            walk[i] = 0;
        }
    }

    // `n` timer seconds at one set of readings; the field passes 1. ascent is the activity's
    // total so far. Missing readings are left out, never counted as zero.
    function add(n, speed, hr, cadence, walking, ascent) as Void {
        if (secs / width >= BINS) {
            merge();
        }
        var i = secs / width;
        secs += n;
        if (ascent == null) {
            if (secs > WARM_UP) { climbKnown = false; }
        } else {
            if (lastAscent != null && ascent > lastAscent) {
                climb[i] += ascent - lastAscent;
            }
            lastAscent = ascent;
        }
        segSecs += n;
        if (speed == null || speed < 0.3) {
            return;
        }
        segMetres += speed * n;
        if (walking || (cadence != null && cadence > 0 && cadence < WALK_CADENCE)) {
            walk[i] += n;
            walked += n;
            return;
        }
        run[i] += n;
        dist[i] += speed * n;
        if (hr != null && hr > 0) {
            beats[i] += hr * n;
            beatSecs[i] += n;
        }
    }

    private function merge() as Void {
        var all = [run, dist, beats, beatSecs, climb, walk];
        for (var a = 0; a < all.size(); a += 1) {
            for (var i = 0; i < BINS / 2; i += 1) {
                all[a][i] = all[a][2 * i] + all[a][2 * i + 1];
            }
        }
        clear(BINS / 2);
        width *= 2;
    }

    // A lap or a workout step ended. Garmin reports both for one step, a moment apart, so a
    // segment of under five seconds stays open.
    function lap() as Void {
        if (segSecs < 5) {
            return;
        }
        if (segments.size() < MAX_SEGMENTS) {
            segments.add([segSecs, segMetres]);
        }
        segSecs = 0;
        segMetres = 0.0;
    }

    // Snapshot the watch totals before reset. Cadence is reported in cycles/min.
    // A treadmill calibration made later at save cannot be known here.
    function stopped(ms, metres, pulse, rpm, unit, indoor) {
        if (secs == 0 && (ms == null || ms <= 0)) { return null; }
        var elapsed = ms != null && ms > 0 ? ms : secs * 1000;
        var distance = metres != null && metres >= 0 ? metres : null;
        var detail = result();
        if (indoor && detail != null) {
            detail["verdict"] = null;
            detail["advice"] = null;
            detail["pace"] = null;
        }
        return {
            "time" => RunMath.clock(elapsed),
            "distance" => distance == null ? "--" : RunMath.distance(distance, unit),
            "unit" => unit > 1000 ? "mi" : "km",
            "average" => distance == null ? "--:--" : pace(distance * 1000.0 / elapsed),
            "paceUnit" => paceUnit > 1000 ? "/mi" : "/km",
            "hr" => pulse != null && pulse > 0 ? pulse.format("%d") : "--",
            "spm" => rpm != null && rpm > 0 ? (rpm * 2).format("%d") : "--",
            "indoor" => indoor, "detail" => detail
        };
    }

    // The recap, or null while the run is too short to say anything:
    //   "verdict", "advice" (or null) and "pace" (metres per second the advice names, or null),
    //   "secs"; for a steady run "a" and "b", each half's [m/s, bpm or null], and "line" and
    //   "pulse" to draw; for reps "reps", each rep's [seconds, m/s]; for walking "run" and
    //   "walk" in seconds and "speed", the running part's m/s.
    function result() as Lang.Dictionary or Null {
        var reps = fastSegments();
        if (reps.size() >= 3) {
            return repsResult(reps);
        }
        var running = 0;
        var metres = 0.0;
        var allRun = 0;
        var allMetres = 0.0;
        var first = (WARM_UP + width - 1) / width;
        for (var i = 0; i < BINS; i += 1) {
            allRun += run[i];
            allMetres += dist[i];
            if (i >= first) {
                running += run[i];
                metres += dist[i];
            }
        }
        if (secs >= WARM_UP + MIN_RUNNING && allRun > 0 && walked >= secs * WALK_SHARE) {
            return {"verdict" => walkedLate() ? WALKED_LATE : RUN_WALK, "advice" => null, "pace" => null,
                "secs" => secs, "run" => allRun, "walk" => walked, "speed" => allMetres / allRun};
        }
        if (running < MIN_RUNNING) {
            return null;
        }
        return steadyResult(first, running, metres);
    }

    // Whether four fifths of the walking came after the run's middle.
    private function walkedLate() {
        var before = 0;
        for (var i = 0; (i + 1) * width <= secs / 2; i += 1) {
            before += walk[i];
        }
        return before * 5 <= walked;
    }

    private function steadyResult(first, running, metres) as Lang.Dictionary {
        // Halves of the running seconds: walking and stops belong to neither.
        var half = running / 2.0;
        var sums = [[0.0, 0.0, 0.0, 0.0, 0.0], [0.0, 0.0, 0.0, 0.0, 0.0]];
        var seen = 0.0;
        var line = [];
        var pulse = [];
        for (var i = first; i < BINS; i += 1) {
            if (run[i] == 0) {
                continue;
            }
            var share = (half - seen) / run[i];
            share = share < 0 ? 0.0 : (share > 1 ? 1.0 : share);
            seen += run[i];
            var parts = [share, 1.0 - share];
            for (var h = 0; h < 2; h += 1) {
                sums[h][0] += run[i] * parts[h];
                sums[h][1] += dist[i] * parts[h];
                sums[h][2] += beats[i] * parts[h];
                sums[h][3] += beatSecs[i] * parts[h];
                sums[h][4] += climb[i] * parts[h];
            }
            // A bin with only a few running seconds would draw a spike.
            if (run[i] * 2 >= width) {
                line.add(dist[i] / run[i]);
                pulse.add(beatSecs[i] > 0 ? beats[i].toFloat() / beatSecs[i] : null);
            }
        }
        var a = averages(sums[0]);
        var b = averages(sums[1]);
        // Positive when the second half took longer per kilometre.
        var slower = a[0] / b[0] - 1.0;
        var harder = (a[1] != null && b[1] != null) ? b[1] - a[1] : null;
        var gap = (sums[1][4] / sums[1][1] - sums[0][4] / sums[0][1]) * 1000;
        var level = climbKnown && gap < CLIMB_GAP && gap > -CLIMB_GAP;
        var verdict = STEADY;
        var advice = SAME_AGAIN;
        var pace = null;
        if (slower >= PACE_CHANGE) {
            // Slower on the flat with a heart rate that did not come down: the start cost it.
            // Hills, or a heart rate that fell too, may be the plan.
            var paid = level && harder != null && harder > -3;
            verdict = paid ? FAST_START : SLOWER_LATE;
            advice = paid ? START_AT : null;
            pace = paid ? metres / running : null;
        } else if (slower <= -PACE_CHANGE) {
            verdict = FASTER_LATE;
            advice = null;
        } else if (harder != null && harder >= HARDER_BPM) {
            verdict = HARDER_LATE;
            advice = level ? START_SLOWER : null;
        } else if (!climbKnown || harder == null) {
            advice = null;
        }
        return {"verdict" => verdict, "advice" => advice, "pace" => pace, "secs" => secs,
            "a" => a, "b" => b, "line" => line, "pulse" => pulse};
    }

    private function averages(sum as Lang.Array) as Lang.Array {
        return [sum[1] / sum[0], sum[3] > 0 ? sum[2] / sum[3] : null];
    }

    // The segments at least 15% faster than both neighbours: the reps of an interval session,
    // whether a workout or the lap key marked them. Kilometre laps of a steady run have none.
    private function fastSegments() as Lang.Array {
        var all = segments.slice(0, null);
        if (segSecs >= 20) {
            all.add([segSecs, segMetres]);
        }
        var found = [];
        for (var i = 0; i < all.size(); i += 1) {
            var time = all[i][0];
            if (time < 20 || time > 1200) {
                continue;
            }
            var speed = all[i][1] / time;
            if (speed >= 1.0 && (i > 0 || all.size() > 1)
                    && (i == 0 || speed >= 1.15 * all[i - 1][1] / all[i - 1][0])
                    && (i == all.size() - 1 || speed >= 1.15 * all[i + 1][1] / all[i + 1][0])) {
                found.add([time, speed]);
            }
        }
        return found;
    }

    private function repsResult(reps as Lang.Array) as Lang.Dictionary {
        var n = reps.size();
        var times = new [n];
        var metres = new [n];
        var paces = new [n];
        for (var i = 0; i < n; i += 1) {
            times[i] = reps[i][0];
            metres[i] = reps[i][0] * reps[i][1];
            paces[i] = 1000.0 / reps[i][1];
        }
        var middle = median(paces);
        var first = paces[0];
        var last = paces[n - 1];
        var verdict = REPS_UNEVEN;
        var advice = null;
        if (!alike(times) && !alike(metres)) {
            // A ladder's reps are meant to differ.
            verdict = REPS_MIXED;
        } else if (first < middle * 0.97) {
            verdict = REPS_FIRST_FAST;
            advice = FIRST_REP_AT;
        } else if (last > middle * 1.03) {
            verdict = REPS_FADED;
        } else if (last <= first * 0.97) {
            verdict = REPS_FASTER;
            advice = FIRST_REP_AT;
        } else if (within(paces, middle, 0.03)) {
            verdict = REPS_EVEN;
            advice = SAME_AGAIN;
        }
        return {"verdict" => verdict, "advice" => advice, "secs" => secs, "reps" => reps,
            "pace" => advice == FIRST_REP_AT ? 1000.0 / middle : null};
    }

    private function alike(values as Lang.Array) {
        return within(values, median(values), 0.25);
    }

    private function within(values as Lang.Array, middle, share) {
        for (var i = 0; i < values.size(); i += 1) {
            if ((values[i] - middle).abs() > middle * share) {
                return false;
            }
        }
        return true;
    }

    private function median(values as Lang.Array) {
        var sorted = values.slice(0, null);
        for (var i = 1; i < sorted.size(); i += 1) {
            for (var j = i; j > 0 && sorted[j] < sorted[j - 1]; j -= 1) {
                var swap = sorted[j];
                sorted[j] = sorted[j - 1];
                sorted[j - 1] = swap;
            }
        }
        var n = sorted.size();
        return n % 2 == 1 ? sorted[n / 2] : (sorted[n / 2 - 1] + sorted[n / 2]) / 2.0;
    }

    // Speed as a pace to aim for: whole five seconds per kilometre or mile.
    function target(speed) {
        var s = ((paceUnit / speed) / 5 + 0.5).toNumber() * 5;
        return (s / 60).format("%d") + ":" + (s % 60).format("%02d");
    }

    function pace(speed) {
        return RunMath.pace(speed, paceUnit);
    }
}

// One short record per finished run, kept on the watch only, so a later version can tell the
// athlete whether the last advice worked. Uninstalling the field deletes it.
module RunLog {
    const KEY = "runLog";
    const KEEP = 30;

    // [finished at, verdict, advice, advised m/s, seconds, then each half's m/s and bpm or each
    // rep's m/s].
    function save(result as Lang.Dictionary, now) as Void {
        var entry = [now, result["verdict"], result["advice"], result["pace"], result["secs"]];
        if (result["a"] != null) {
            entry.addAll([result["a"][0], result["a"][1], result["b"][0], result["b"][1]]);
        } else if (result["reps"] != null) {
            for (var i = 0; i < result["reps"].size() && i < 20; i += 1) {
                entry.add(result["reps"][i][1]);
            }
        }
        try {
            var log = Application.Storage.getValue(KEY);
            if (!(log instanceof Lang.Array)) {
                log = [];
            }
            log.add(entry);
            if (log.size() > KEEP) {
                log = log.slice(log.size() - KEEP, null);
            }
            Application.Storage.setValue(KEY, log);
        } catch (error) {
            // Full storage loses the record, never the run or the page.
        }
    }
}
