import Toybox.Lang;

// Which speed form the cyclops takes, and so which scene runs behind it, from how fast this run
// is going against its own median. Nothing here draws, so the on-device tests can check it.
//
// A run without repeats takes the same levels one kilometre at a time (`touring`).
//
// Levels: 0 running on the trail, 1 the scooter in the street, 2 the box car on the road,
// 3 the cape rising into the stars. A level is decided from the average speed of the last
// `window` running seconds, compared with the median speed of every running second so far; once
// a level starts it plays for at least `hold` seconds, its two transition seconds included,
// and the next decision moves one level up or down, never more. Leaving a level takes the
// average three points below what entering it took, so a pace on a threshold does not flicker.
// A second faster than 1.5 times the median counts as 1.5 times it in the average, so one GPS
// spike does not start a form.
class Ride {
    static const UP = [1.06, 1.12, 1.20];
    static const DOWN = [1.03, 1.09, 1.17];
    // Seconds a change is drawn as a transition: the new scene coming in, or the ground falling
    // away under the cape.
    static const TRANSITION = 2;
    // The median is kept as a count per 0.02 m/s, up to 10 m/s.
    static const STEP = 0.02;
    static const BUCKETS = 500;
    static const SPIKE = 1.5;

    var level = 0;
    // The level before the last change, and the moving seconds since it.
    var from = 0;
    var since = 0;

    // Only the fast part of an interval session takes a form: on an easy run a form would reward
    // speeding up. The median is counted either way.
    var allowed = true;
    // Any other run goes through the levels by distance instead: visit() sets them, and add()
    // only counts the median, in case the run turns out to have repeats.
    var touring = false;

    private var window;
    private var minSamples;
    private var hold;
    private var counts as Lang.Array<Lang.Number>;
    private var total = 0;
    private var recent as Lang.Array;
    private var head = 0;
    private var filled = 0;
    private var sum = 0.0;

    function initialize(seconds, samples, holdSeconds) {
        window = seconds;
        minSamples = samples;
        hold = holdSeconds;
        counts = new Lang.Array<Lang.Number>[BUCKETS];
        recent = new [window];
        reset();
    }

    function reset() as Void {
        for (var i = 0; i < counts.size(); i += 1) {
            counts[i] = 0;
        }
        total = 0;
        head = 0;
        filled = 0;
        sum = 0.0;
        level = 0;
        from = 0;
        since = 0;
        touring = false;
    }

    // One second of a touring run at the place its distance has reached: a level, entered with
    // the same two transition seconds as a speed form. Pauses count, so none stops half way.
    function visit(place) as Void {
        since += 1;
        if (place != level && since >= TRANSITION) {
            from = level;
            level = place;
            since = 0;
        }
    }

    // One moving, running second at speed metres per second. Walking, standing and pauses are
    // not passed here; settle() handles them.
    function add(speed) as Void {
        if (speed == null || speed <= 0) {
            return;
        }
        var v = speed.toFloat();
        var bucket = (v / STEP).toNumber();
        if (bucket >= BUCKETS) {
            bucket = BUCKETS - 1;
        }
        counts[bucket] += 1;
        total += 1;
        var m = median();
        if (m != null && v > m * SPIKE) {
            v = m * SPIKE;
        }
        if (filled == window) {
            sum -= recent[head];
        } else {
            filled += 1;
        }
        recent[head] = v;
        sum += v;
        head = (head + 1) % window;
        if (touring) {
            return;
        }
        since += 1;
        if (filled < window || total < minSamples || since < hold || m == null || m <= 0) {
            return;
        }
        var want = allowed ? levelFor((sum / filled) / m) : 0;
        if (want != level) {
            from = level;
            level += (want > level) ? 1 : -1;
            since = 0;
        }
    }

    // The level an average this many times the median asks for, from the current level.
    function levelFor(ratio) {
        var want = 0;
        for (var i = 0; i < UP.size(); i += 1) {
            if (ratio >= UP[i]) {
                want = i + 1;
            }
        }
        if (want < level && ratio >= DOWN[level - 1]) {
            want = level;
        }
        return want;
    }

    // Walking, stopping or a pause ends any form at once, without a transition: the run has
    // broken off, and what it does next starts from the trail and holds it again.
    function settle() as Void {
        from = 0;
        level = 0;
        since = 0;
    }

    // 0 or 1 during the two seconds after a change, null when the scene is steady.
    function phase() {
        return (from != level && since < TRANSITION) ? since : null;
    }

    // The median moving speed so far in metres per second, or null before any.
    function median() {
        if (total == 0) {
            return null;
        }
        var half = (total + 1) / 2;
        var seen = 0;
        for (var i = 0; i < BUCKETS; i += 1) {
            seen += counts[i];
            if (seen >= half) {
                return (i + 0.5) * STEP;
            }
        }
        return null;
    }
}
