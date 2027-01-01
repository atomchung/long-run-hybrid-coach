import Toybox.Graphics;
import Toybox.Lang;
import Toybox.WatchUi;

// The page after the stop button: what happened and, when the readings support it, what to do
// next time, as two lines of one size; then the run itself drawn in about five frames, one a
// second, with the cyclops acting it out; then the numbers behind the verdict.
module RecapPage {
    const FRAMES = 5;

    // frame counts seconds since the stop; sprites is a method that loads a drawable.
    function draw(p as Painter, recap as RunRecap, result as Lang.Dictionary, frame, sprites as Lang.Method) as Void {
        if (result["time"] != null) {
            frame = frame % 15;
            if (frame < 5 || result["detail"] == null) {
                summary(p, result);
                return;
            }
            frame -= 5;
            result = result["detail"];
        }
        if (frame > FRAMES) {
            frame = FRAMES;
        }
        header(p, recap, result);
        if (result["reps"] != null) {
            reps(p, recap, result["reps"], frame, sprites);
        } else if (result["walk"] != null) {
            walk(p, recap, result, frame, sprites);
        } else {
            steady(p, recap, result, frame, sprites);
        }
    }

    function summary(p as Painter, data as Lang.Dictionary) as Void {
        var title = word(data["indoor"] ? Rez.Strings.IndoorSummary : Rez.Strings.RunSummary);
        p.text(227, 52, lineFont(p, [title], [255], 40), title, Ink.GOLD);
        var time = data["time"];
        var font = Face.vector(Face.ROW_FACE, p.len(76));
        if (font == null || !p.fits([time], font, [315])) { font = lineFont(p, [time], [315], 72); }
        p.text(227, 116, font, time, Ink.CREAM);
        p.pen(2, Ink.LINE);
        p.line(58, 163, 396, 163);
        p.line(227, 182, 227, 372);
        var labels = [data["unit"], data["paceUnit"], "bpm", "spm"];
        var values = [data["distance"], data["average"], data["hr"], data["spm"]];
        for (var i = 0; i < 4; i += 1) {
            var x = i % 2 == 0 ? 139 : 315;
            var y = i < 2 ? 210 : 321;
            var colour = i == 2 ? Ink.CORAL : Ink.CREAM;
            var face = Face.vector(Face.ROW_FACE, p.len(56));
            if (face == null || !p.fits([values[i]], face, [155])) {
                face = lineFont(p, [values[i]], [155], 54);
            }
            p.text(x, y, face, values[i], colour);
            p.text(x, y + 48, lineFont(p, [labels[i]], [125], 36), labels[i], Ink.DIM);
        }
    }

    function word(id) {
        return WatchUi.loadResource(id);
    }

    function verdictText(verdict) {
        return word([Rez.Strings.FastStart, Rez.Strings.HarderLate, Rez.Strings.Steady, Rez.Strings.FasterLate,
            Rez.Strings.SlowerLate, Rez.Strings.WalkedLate, Rez.Strings.RunWalk, Rez.Strings.RepsFaster,
            Rez.Strings.RepsFirstFast, Rez.Strings.RepsFaded, Rez.Strings.RepsEven, Rez.Strings.RepsUneven,
            Rez.Strings.RepsMixed][verdict]);
    }

    function adviceText(recap as RunRecap, result as Lang.Dictionary) {
        var advice = result["advice"];
        if (advice == null) {
            return null;
        }
        var text = word([Rez.Strings.StartAt, Rez.Strings.StartSlower, Rez.Strings.FirstRepAt, Rez.Strings.SameAgain][advice]);
        if (advice == RunRecap.START_SLOWER) {
            return Lang.format(text, [RunRecap.SLOWER_BY]);
        }
        return result["pace"] == null ? text : Lang.format(text, [recap.target(result["pace"])]);
    }

    // The largest system font that keeps every line inside its width and height. System fonts,
    // because the watch's vector faces hold no Chinese.
    function lineFont(p as Painter, lines as Lang.Array, widths as Lang.Array, height) {
        var fonts = [Graphics.FONT_MEDIUM, Graphics.FONT_SMALL, Graphics.FONT_TINY, Graphics.FONT_XTINY];
        for (var i = 0; i < fonts.size(); i += 1) {
            if (p.dc.getFontHeight(fonts[i]) <= height * p.k && p.fits(lines, fonts[i], widths)) {
                return fonts[i];
            }
        }
        return Graphics.FONT_XTINY;
    }

    function header(p as Painter, recap as RunRecap, result as Lang.Dictionary) as Void {
        var minutes = (result["secs"] / 60).format("%d");
        var title = result["reps"] != null
            ? Lang.format(word(Rez.Strings.RepsTitle), [result["reps"].size(), minutes])
            : Lang.format(word(Rez.Strings.RunTitle), [minutes]);
        p.text(227, 44, lineFont(p, [title], [220], 34), title, Ink.DIM);
        if (result["verdict"] == null) {
            var label = word(result["reps"] != null ? Rez.Strings.RepPaces :
                (result["walk"] != null ? Rez.Strings.RunWalk : Rez.Strings.Halves));
            p.text(227, 112, lineFont(p, [label], [360], 60), label, Ink.CREAM);
            return;
        }
        var said = verdictText(result["verdict"]);
        var advice = adviceText(recap, result);
        if (advice == null) {
            p.text(227, 112, lineFont(p, [said], [370], 62), said, Ink.CREAM);
            return;
        }
        var font = lineFont(p, [said, advice], [340, 390], 52);
        p.text(227, 88, font, said, Ink.CREAM);
        p.text(227, 137, font, advice, Ink.CREAM);
    }

    // A sprite of the small set with its feet at (x, y). In a sprite's own box the feet are at
    // (108, 125) of 159 x 136; the small set is drawn at 0.64 of that.
    function mascot(p as Painter, sprites as Lang.Method, id, x, y) as Void {
        p.dc.drawBitmap(p.x(x - 69), p.y(y - 80), sprites.invoke(id));
    }

    function digits(p as Painter, value, size) {
        var font = Face.vector(Face.ROW_FACE, (size * p.k).toNumber());
        return font != null ? font : lineFont(p, [value], [110], size + 8);
    }

    // Two labelled values side by side, the second in coral, and a line below them.
    function pair(p as Painter, labels as Lang.Array, values as Lang.Array, arrow, below) as Void {
        var small = lineFont(p, labels, [140, 140], 34);
        // A watch whose smallest font is still too wide gets its labels further apart.
        var out = p.fits(labels, small, [140, 140]) ? 0 : 26;
        p.text(150 - out, 330, small, labels[0], Ink.DIM);
        p.text(304 + out, 330, small, labels[1], Ink.DIM);
        p.text(150, 369, digits(p, values[0], 56), values[0], Ink.CREAM);
        p.text(304, 369, digits(p, values[1], 56), values[1], Ink.CORAL);
        if (arrow) {
            p.pen(3, Ink.DIM);
            p.line(214, 372, 240, 372);
            p.line(233, 366, 240, 372);
            p.line(233, 378, 240, 372);
        }
        if (below != null) {
            p.text(227, 412, lineFont(p, [below], [230], 34), below, Ink.DIM);
        }
    }

    // Pace, and heart rate when that is what changed, as lines the cyclops runs along.
    function steady(p as Painter, recap as RunRecap, result as Lang.Dictionary, frame, sprites) as Void {
        var hard = result["verdict"] == RunRecap.HARDER_LATE ||
            (result["verdict"] == null && result["a"][1] != null && result["b"][1] != null);
        var part = (frame + 1.0) / FRAMES;
        if (part > 1) {
            part = 1.0;
        }
        var tip;
        if (hard) {
            trace(p, result["line"], 0.30, part, 4, Ink.DIM);
            tip = trace(p, result["pulse"], 0.12, part, 6, Ink.CORAL);
        } else {
            p.pen(2, Ink.OFF);
            for (var y = 222; y < 312; y += 12) {
                p.line(227, y, 227, y + 5);
            }
            tip = trace(p, result["line"], 0.18, part, 6, Ink.CREAM);
        }
        var done = part >= 1;
        if (tip != null) {
            mascot(p, sprites, done ? Rez.Drawables.TinySit : (frame % 2 == 0 ? Rez.Drawables.TinyRun0 : Rez.Drawables.TinyRun1),
                tip[0], tip[1] - 4);
        }
        if (!done) {
            return;
        }
        var a = result["a"];
        var b = result["b"];
        var paces = recap.pace(a[0]) + " > " + recap.pace(b[0]);
        if (hard) {
            pair(p, [word(Rez.Strings.FirstHalfHr), word(Rez.Strings.SecondHalfHr)],
                [a[1].format("%.0f"), b[1].format("%.0f")], true, Lang.format(word(Rez.Strings.PaceLine), [paces]));
        } else {
            var hearts = (a[1] == null || b[1] == null) ? null
                : Lang.format(word(Rez.Strings.HrLine), [a[1].format("%.0f") + " > " + b[1].format("%.0f")]);
            pair(p, [word(Rez.Strings.FirstHalf), word(Rez.Strings.SecondHalf)], [recap.pace(a[0]), recap.pace(b[0])], true, hearts);
        }
    }

    // values as one line across the lane, up to `part` of its length; returns where it ends.
    // The scale spans at least `span` of the middle value, so a steady run looks steady.
    function trace(p as Painter, values as Lang.Array, span, part, width, colour) {
        var low = null;
        var high = null;
        for (var i = 0; i < values.size(); i += 1) {
            var v = values[i];
            if (v != null) {
                low = (low == null || v < low) ? v : low;
                high = (high == null || v > high) ? v : high;
            }
        }
        if (low == null || values.size() < 2) {
            return null;
        }
        var middle = (low + high) / 2.0;
        var range = high - low;
        if (range < middle * span) {
            range = middle * span;
        }
        var last = [0.0, 0.0];
        var drawn = false;
        var end = (values.size() - 1) * part;
        p.pen(width, colour);
        for (var i = 0; i < values.size() && i <= end + 0.001; i += 1) {
            if (values[i] == null) {
                continue;
            }
            var at = [62 + 306.0 * i / (values.size() - 1), 272 - (values[i] - middle) / range * 62];
            if (drawn) {
                p.line(last[0], last[1], at[0], at[1]);
                p.dc.fillCircle(p.x(at[0]), p.y(at[1]), p.len(width) / 2);
            }
            last = at;
            drawn = true;
        }
        return drawn ? last : null;
    }

    // One step per rep, higher for faster; the cyclops jumps up them.
    function reps(p as Painter, recap as RunRecap, all as Lang.Array, frame, sprites) as Void {
        var n = all.size();
        var shown = frame >= FRAMES - 1 ? n : (n * frame + FRAMES - 2) / (FRAMES - 1);
        var slowest = all[0][1];
        var fastest = all[0][1];
        for (var i = 1; i < n; i += 1) {
            slowest = all[i][1] < slowest ? all[i][1] : slowest;
            fastest = all[i][1] > fastest ? all[i][1] : fastest;
        }
        // At least a tenth of the pace fills the scale, so even reps look even.
        var range = fastest - slowest;
        if (range < fastest * 0.08) {
            range = fastest * 0.08;
        }
        var step = n > 5 ? 310.0 / n : 78.0;
        var left = 227 - step * n / 2;
        var bar = step * 0.82;
        var top = 0;
        // A pace under every step where they fit side by side, else the first and the last.
        var slowText = recap.pace(slowest);
        var each = n <= 5 && p.fits([slowText], digits(p, slowText, 42), [step - 4]);
        for (var i = 0; i < n; i += 1) {
            var x = left + i * step + (step - bar) / 2;
            if (i >= shown) {
                p.rect(x, 292, bar, 48, 2, Ink.OFF);
                continue;
            }
            var height = 52 + 40 * (all[i][1] - slowest) / range;
            top = 340 - height;
            p.box(x, top, bar, height, i == n - 1 ? Ink.CORAL : Ink.CREAM);
            if (each) {
                var pace = recap.pace(all[i][1]);
                p.text(x + bar / 2, 364, digits(p, pace, 42), pace, i == n - 1 ? Ink.CORAL : Ink.CREAM);
            }
        }
        if (shown > 0) {
            mascot(p, sprites, shown == n ? Rez.Drawables.TinyCheer : (frame % 2 == 0 ? Rez.Drawables.TinyRun0 : Rez.Drawables.TinyRun1),
                left + (shown - 0.5) * step, top);
        }
        if (!each && shown == n) {
            var ends = recap.pace(all[0][1]) + " > " + recap.pace(all[n - 1][1]);
            p.text(227, 374, digits(p, ends, 40), ends, Ink.CREAM);
        }
    }

    // The time split into running and walking, the cyclops crossing from one to the other.
    function walk(p as Painter, recap as RunRecap, result as Lang.Dictionary, frame, sprites) as Void {
        var total = result["run"] + result["walk"];
        var split = 66 + 322.0 * result["run"] / total;
        p.box(66, 256, split - 69, 26, Ink.CORAL);
        p.box(split + 3, 256, 388 - split - 3, 26, Ink.OFF);
        var x = 84 + 286.0 * frame / FRAMES;
        var feet = frame % 2 == 0;
        mascot(p, sprites, x < split ? (feet ? Rez.Drawables.TinyRun0 : Rez.Drawables.TinyRun1)
            : (feet ? Rez.Drawables.TinyWalk0 : Rez.Drawables.TinyWalk1), x, 254);
        pair(p, [word(Rez.Strings.Ran), word(Rez.Strings.Walked)], [RunMath.clock(result["run"] * 1000), RunMath.clock(result["walk"] * 1000)],
            false, Lang.format(word(Rez.Strings.RunPaceLine), [recap.pace(result["speed"])]));
    }
}
