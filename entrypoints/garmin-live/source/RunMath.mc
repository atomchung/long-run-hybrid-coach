import Toybox.Lang;
import Toybox.Time;
import Toybox.Time.Gregorian;

// What the field shows, worked out from Activity.Info. Nothing here draws, so the on-device
// tests can check it without a screen.
module RunMath {
    // Heart-rate zone 1 to 5 from Garmin's thresholds [min zone 1, max zone 1, max zone 2,
    // max zone 3, max zone 4, max zone 5], or null when the heart rate or the zones are
    // missing. Below zone 1 reads as zone 1 and above zone 5 as zone 5.
    function zoneFor(hr, zones) {
        if (hr == null || zones == null || !(zones instanceof Lang.Array) || zones.size() < 6) {
            return null;
        }
        for (var i = 1; i <= 5; i += 1) {
            if (zones[i] == null) {
                return null;
            }
            if (hr <= zones[i]) {
                return i;
            }
        }
        return 5;
    }

    // Timer time as m:ss, or h:mm:ss from an hour on.
    function clock(ms) {
        if (ms == null || ms < 0) {
            ms = 0;
        }
        var s = ms / 1000;
        var h = s / 3600;
        var m = (s % 3600) / 60;
        var sec = s % 60;
        if (h > 0) {
            return h.format("%d") + ":" + m.format("%02d") + ":" + sec.format("%02d");
        }
        return m.format("%d") + ":" + sec.format("%02d");
    }

    // Epoch seconds as the watch's local HH:MM, or "--:--" for none.
    function wallClock(seconds) {
        if (!(seconds instanceof Lang.Number)) {
            return "--:--";
        }
        var info = Gregorian.info(new Time.Moment(seconds), Time.FORMAT_SHORT);
        return info.hour.format("%02d") + ":" + info.min.format("%02d");
    }

    // Seconds per kilometre or mile as m:ss; "--:--" when not moving or slower than 99:59.
    function pace(speed, unitMetres) {
        if (speed == null || speed < 0.3) {
            return "--:--";
        }
        var s = (unitMetres / speed + 0.5).toNumber();
        if (s >= 6000) {
            return "--:--";
        }
        return (s / 60).format("%d") + ":" + (s % 60).format("%02d");
    }

    // Kilometres or miles to two decimals, cut rather than rounded, as Garmin shows them.
    function distance(metres, unitMetres) {
        if (metres == null || metres < 0) {
            metres = 0;
        }
        var hundredths = (metres * 100.0 / unitMetres).toNumber();
        return (hundredths / 100).format("%d") + "." + (hundredths % 100).format("%02d");
    }

    // Whole kilometres (or miles) run so far.
    function marksPassed(metres, unitMetres) {
        if (metres == null || metres <= 0) {
            return 0;
        }
        return (metres / unitMetres).toNumber();
    }

    // Where the jogging or walking mascot looks, so the eye moves only when something happens:
    // at the athlete during a step stamp and for a moment after a cheer ends; at the next km
    // flag once it is on screen, lower as it comes closer; otherwise :rest, its usual gaze.
    // cheerEnd and stampEnd are the System.getTimer ticks those events end at (0 for none);
    // flagAhead is how far ahead of the runner the next flag stands, in design pixels, or null.
    const LOOK_BACK_MS = 2000;
    const FLAG_SEEN = 230;
    const FLAG_NEAR = 110;

    function gaze(ticks, cheerEnd, stampEnd, flagAhead) {
        if (ticks < stampEnd || (cheerEnd > 0 && ticks >= cheerEnd && ticks < cheerEnd + LOOK_BACK_MS)) {
            return :you;
        }
        if (flagAhead != null && flagAhead > 0 && flagAhead < FLAG_SEEN) {
            return (flagAhead > FLAG_NEAR) ? :ahead : :down;
        }
        return :rest;
    }

    // The account address as the two lines the field shows it on: what comes before the last
    // "@", then the "@" and the domain. A value with no "@" in the middle stays one line.
    function accountLines(value) as Lang.Array {
        var at = null;
        var rest = value;
        var offset = 0;
        var found = rest.find("@");
        while (found != null) {
            at = offset + found;
            offset = at + 1;
            rest = value.substring(offset, value.length());
            found = rest.find("@");
        }
        if (at == null || at == 0 || at == value.length() - 1) {
            return [value, null];
        }
        return [value.substring(0, at), value.substring(at, value.length())];
    }

    // Largest whole number not above value, for scroll positions that can be negative.
    function floorDiv(value, divisor) {
        var q = (value / divisor).toNumber();
        if (q * divisor > value) {
            q -= 1;
        }
        return q;
    }
}

// The run's own walking rule, as in live_run.py: walking is a cadence below 80% of this run's
// median moving cadence. The median means nothing until enough moving seconds are counted.
class CadenceMedian {
    static const MIN_SAMPLES = 30;
    private var counts as Lang.Array<Lang.Number>;
    private var total = 0;

    function initialize() {
        counts = new Lang.Array<Lang.Number>[256];
        reset();
    }

    function reset() as Void {
        for (var i = 0; i < counts.size(); i += 1) {
            counts[i] = 0;
        }
        total = 0;
    }

    function add(cadence) as Void {
        if (cadence != null && cadence > 0 && cadence < counts.size()) {
            counts[cadence] += 1;
            total += 1;
        }
    }

    function median() {
        if (total < MIN_SAMPLES) {
            return null;
        }
        var half = (total + 1) / 2;
        var seen = 0;
        for (var i = 0; i < counts.size(); i += 1) {
            seen += counts[i];
            if (seen >= half) {
                return i;
            }
        }
        return null;
    }

    function walking(cadence) {
        var m = median();
        return m != null && cadence != null && cadence > 0 && cadence * 10 < m * 8;
    }
}
