import Toybox.Graphics;
import Toybox.Lang;
import Toybox.Math;
import Toybox.WatchUi;

// Colours of the running field. Coral and cream carry the numbers and the mascot; gold only
// marks an achievement; the five zone colours only appear on the top arc.
module Ink {
    const BLACK = 0x000000;
    const CREAM = 0xF1E6D0;
    const CORAL = 0xFF7A6B;
    const DIM = 0xA89F8C;
    const LINE = 0x2A2620;
    const OFF = 0x4A443B;
    const GOLD = 0xF2C14E;
    const BLUE = 0x4FA3E0;
    const GREEN = 0x5DC46B;
    // Zone 1 to 5 lit, then the same colour at about a quarter strength as the scale.
    const ZONE = [0x9C9C9C, 0x4FA3E0, 0x5DC46B, 0xF59A3A, 0xE5484D];
    const ZONE_DIM = [0x2C2C2C, 0x162E3F, 0x1A371E, 0x452B10, 0x401416];
    // Stones and grass, bush outlines and power lines in the scenes.
    const NEAR = 0x8A806E;
}

// Draws in the 454 x 454 design space of the running field, scaled and centred on the slot.
class Painter {
    var dc as Graphics.Dc;
    var size as Lang.Number;
    var k as Lang.Float;
    var ox as Lang.Float;
    var oy as Lang.Float;

    function initialize(target as Graphics.Dc, side as Lang.Number) {
        dc = target;
        size = side;
        k = size / 454.0;
        ox = (target.getWidth() - size) / 2.0;
        oy = (target.getHeight() - size) / 2.0;
    }

    function x(v) { return (ox + v * k).toNumber(); }
    function y(v) { return (oy + v * k).toNumber(); }
    function len(v) { return (v * k + 0.5).toNumber(); }

    // The same page drawn dy design units lower, for a scene the cyclops is rising out of.
    function shifted(dy) as Painter {
        var q = new Painter(dc, size);
        q.oy = oy + dy * k;
        return q;
    }

    function rect(x0, y0, w, h, width, colour) as Void {
        pen(width, colour);
        dc.drawRectangle(x(x0), y(y0), len(w), len(h));
    }

    function box(x0, y0, w, h, colour) as Void {
        dc.setColor(colour, Graphics.COLOR_TRANSPARENT);
        dc.fillRectangle(x(x0), y(y0), len(w), len(h));
    }

    function pen(width, colour) as Void {
        var w = len(width);
        dc.setPenWidth(w < 1 ? 1 : w);
        dc.setColor(colour, Graphics.COLOR_TRANSPARENT);
    }

    function line(x0, y0, x1, y1) as Void {
        dc.drawLine(x(x0), y(y0), x(x1), y(y1));
    }

    function poly(points as Lang.Array, colour) as Void {
        var out = new [points.size()];
        for (var i = 0; i < points.size(); i += 1) {
            out[i] = [x(points[i][0]), y(points[i][1])];
        }
        dc.setColor(colour, Graphics.COLOR_TRANSPARENT);
        dc.fillPolygon(out);
    }

    function outline(points as Lang.Array, width, colour) as Void {
        pen(width, colour);
        for (var i = 0; i < points.size(); i += 1) {
            var a = points[i];
            var b = points[(i + 1) % points.size()];
            line(a[0], a[1], b[0], b[1]);
        }
    }

    function disc(cx, cy, r, colour) as Void {
        dc.setColor(colour, Graphics.COLOR_TRANSPARENT);
        dc.fillCircle(x(cx), y(cy), len(r));
    }

    function ring(cx, cy, r, width, colour) as Void {
        pen(width, colour);
        dc.drawCircle(x(cx), y(cy), len(r));
    }

    function text(cx, cy, font, value, colour) as Void {
        dc.setColor(colour, Graphics.COLOR_TRANSPARENT);
        dc.drawText(x(cx), y(cy), font, value, Graphics.TEXT_JUSTIFY_CENTER | Graphics.TEXT_JUSTIFY_VCENTER);
    }

    // The largest of the fonts whose rendering of value fits the width (design units).
    function fit(value, fonts as Lang.Array, width) {
        return fitAll([value], fonts, [width]);
    }

    // The largest of the fonts in which each of values fits its own width (design units,
    // in the same order); the last font when none does.
    function fitAll(values as Lang.Array, fonts as Lang.Array, widths as Lang.Array) {
        for (var i = 0; i < fonts.size(); i += 1) {
            if (fits(values, fonts[i], widths)) {
                return fonts[i];
            }
        }
        return fonts[fonts.size() - 1];
    }

    // Whether each of values fits its own width (design units, in the same order) in font.
    function fits(values as Lang.Array, font, widths as Lang.Array) as Lang.Boolean {
        for (var j = 0; j < values.size(); j += 1) {
            if (dc.getTextWidthInPixels(values[j], font) > widths[j] * k) {
                return false;
            }
        }
        return true;
    }
}

module Face {
    const GROUND = 386;
    const RUN_X = 144;
    // Design pixels the ground scrolls per metre run.
    const PX_PER_M = 20.0;
    // Where the sprite box sits in the design space (from the sprite generator).
    const SPRITE_X = 62;
    const SPRITE_Y = 298;
    // Where the speed forms' own box sits.
    const RIDE_X = 54;
    const RIDE_Y = 304;

    // The heart-rate zone across the top of the dial: five segments, the current one lit
    // and thicker. No zone (no heart rate, or zones unavailable) leaves all five dim.
    function arc(p as Painter, zone) as Void {
        var r = p.len(212);
        for (var i = 0; i < 5; i += 1) {
            var lit = zone != null && zone == i + 1;
            p.dc.setPenWidth(p.len(lit ? 16 : 10));
            p.dc.setColor(lit ? Ink.ZONE[i] : Ink.ZONE_DIM[i], Graphics.COLOR_TRANSPARENT);
            var start = 150 - i * 24 - 1.5;
            p.dc.drawArc(p.x(227), p.y(227), r, Graphics.ARC_CLOCKWISE, start, start - 21);
        }
    }

    // The same arc for a workout step with a range: the target is the middle third in green,
    // too easy to its left in blue, too hard to its right in red; the third the athlete is in
    // is lit, with a cream mark at the reading. low and high are the range's ends as text.
    function target(p as Painter, at, low, high) as Void {
        var r = p.len(212);
        var colours = [1, 2, 4];
        var here = at == null ? null : (at < 1.0 / 3 ? 0 : (at > 2.0 / 3 ? 2 : 1));
        for (var i = 0; i < 3; i += 1) {
            var lit = here != null && here == i;
            p.dc.setPenWidth(p.len(lit ? 16 : 10));
            p.dc.setColor(lit ? Ink.ZONE[colours[i]] : Ink.ZONE_DIM[colours[i]], Graphics.COLOR_TRANSPARENT);
            var start = 150 - i * 40 - 1.5;
            p.dc.drawArc(p.x(227), p.y(227), r, Graphics.ARC_CLOCKWISE, start, start - 37);
        }
        if (at != null) {
            var angle = Math.toRadians(150 - 120 * at);
            var x = 227 + 212 * Math.cos(angle);
            var y = 227 - 212 * Math.sin(angle);
            p.disc(x, y, 14, Ink.BLACK);
            p.disc(x, y, 10, Ink.CREAM);
        }
        p.text(166, 57, Graphics.FONT_XTINY, low, Ink.DIM);
        p.text(288, 57, Graphics.FONT_XTINY, high, Ink.DIM);
    }

    function heart(p as Painter, cx, cy, s) as Void {
        p.disc(cx - 6 * s, cy - 2 * s, 7 * s, Ink.CORAL);
        p.disc(cx + 6 * s, cy - 2 * s, 7 * s, Ink.CORAL);
        p.poly([[cx - 12.6 * s, cy], [cx + 12.6 * s, cy], [cx, cy + 14 * s]], Ink.CORAL);
    }

    // Pace: a running shoe with two speed lines, s times its drawn size.
    function shoe(p as Painter, cx, cy, s) as Void {
        var x0 = cx + 4 * s;
        p.poly([[x0 - 10 * s, cy + 8 * s], [x0 - 10 * s, cy - 3 * s], [x0 - 7 * s, cy - 9 * s], [x0 - 3 * s, cy - 9 * s],
                [x0 + 1 * s, cy - 4 * s], [x0 + 8 * s, cy - 1 * s], [x0 + 13 * s, cy + 1 * s], [x0 + 14 * s, cy + 5 * s],
                [x0 + 14 * s, cy + 8 * s]], Ink.DIM);
        p.pen(2 * s, Ink.BLACK);
        p.line(x0 - 10 * s, cy + 4.5 * s, x0 + 14 * s, cy + 4.5 * s);
        p.pen(2.4 * s, Ink.DIM);
        p.line(x0 - 15 * s, cy - 3 * s, x0 - 22 * s, cy - 3 * s);
        p.line(x0 - 14 * s, cy + 3 * s, x0 - 24 * s, cy + 3 * s);
    }

    // Time: a stopwatch, s times its drawn size.
    function stopwatch(p as Painter, cx, cy, s) as Void {
        p.ring(cx, cy + 3 * s, 11 * s, 2.8 * s, Ink.DIM);
        p.dc.setColor(Ink.DIM, Graphics.COLOR_TRANSPARENT);
        p.dc.fillRectangle(p.x(cx - 3.5 * s), p.y(cy - 13 * s), p.len(7 * s), p.len(4 * s));
        p.pen(2.4 * s, Ink.DIM);
        p.line(cx, cy + 3 * s, cx, cy - 4 * s);
        p.line(cx, cy + 3 * s, cx + 4 * s, cy + 6 * s);
        p.line(cx + 9 * s, cy - 6 * s, cx + 12 * s, cy - 9 * s);
    }

    // Distance: a dashed route ending at a map pin, s times its drawn size.
    function pin(p as Painter, cx, cy, s) as Void {
        var x0 = cx - 2 * s;
        p.pen(2.4 * s, Ink.DIM);
        p.line(x0 - 14 * s, cy + 10 * s, x0 - 11 * s, cy + 6 * s);
        p.line(x0 - 7 * s, cy + 5 * s, x0 - 3 * s, cy + 8 * s);
        p.line(x0 + 1 * s, cy + 9 * s, x0 + 4 * s, cy + 7 * s);
        p.disc(x0 + 9 * s, cy - 6 * s, 7 * s, Ink.DIM);
        p.poly([[x0 + 2.5 * s, cy - 4 * s], [x0 + 15.5 * s, cy - 4 * s], [x0 + 9 * s, cy + 8 * s]], Ink.DIM);
        p.disc(x0 + 9 * s, cy - 6 * s, 2.6 * s, Ink.BLACK);
    }

    // Heart rate is the largest number on the page: Roboto at HR_SIZE (a line height in design
    // units), centred at HR_Y above the rule at RULE_TOP.
    const HR_SIZE = 127;
    const HR_Y = 124;
    const RULE_TOP = 186;

    // The middle row: pace, time and distance centred at ROW_X, split by rules at ROW_RULES,
    // each at most ROW_WIDTH wide, which leaves 7 units between every number and a rule. Time
    // has the widest cell, because h:mm:ss is the longest value the row shows.
    const ROW_RULES = [147, 307];
    // Nothing is smaller than the smallest system font, whose h:mm:ss in Chinese needs more room.
    // Pace and distance at their full ROW_WIDTH still keep 4 units off these.
    const ROW_RULES_SYSTEM = [144, 310];
    const ROW_X = [80, 227, 374];
    const ROW_WIDTH = [120, 146, 120];
    const ROW_Y = 259;
    const ICON_Y = 209;
    const ICON_SCALE = 1.2;
    // The row is drawn in the watch's own condensed Roboto, which fits more height into the
    // same width, at most ROW_MAX tall; system fonts only where that face is missing.
    const ROW_FACE = "RobotoCondensedRegular";
    const ROW_MAX = 80;
    const ROW_FONTS = [Graphics.FONT_NUMBER_MILD, Graphics.FONT_LARGE, Graphics.FONT_MEDIUM, Graphics.FONT_SMALL,
        Graphics.FONT_TINY, Graphics.FONT_XTINY];

    var vectors = {};

    // The watch's face at size pixels tall, or null where this watch does not have it. Watches
    // without vector fonts lack the call itself, and calling it there ends the app: a missing
    // symbol is an error that try/catch does not catch.
    function vector(face as Lang.String, size as Lang.Number) {
        if (!(Graphics has :getVectorFont)) {
            return null;
        }
        var key = face + size;
        var font = vectors.get(key);
        if (font == null) {
            try {
                font = Graphics.getVectorFont({:face => face, :size => size});
            } catch (e) {
                font = null;
            }
            if (font == null) {
                return null;
            }
            // A handful of sizes are in use during a run; never let the cache grow past that.
            if (vectors.size() >= 8) {
                vectors = {};
            }
            vectors.put(key, font);
        }
        return font;
    }

    function hrFont(p as Painter, value) {
        var font = vector("RobotoRegular", (HR_SIZE * p.k).toNumber());
        return font != null ? font : p.fit(value, [Graphics.FONT_NUMBER_HOT, Graphics.FONT_NUMBER_MEDIUM], 230);
    }

    // One size for pace, time and distance: the largest in which all three fit their cells.
    // A timer past the hour takes its neighbours down with it instead of running into them.
    function rowFont(p as Painter, values as Lang.Array) {
        var probe = vector(ROW_FACE, 100);
        if (probe == null) {
            return p.fitAll(values, ROW_FONTS, ROW_WIDTH);
        }
        // Widths grow with the size, so the probe's widths give the size to start from.
        var size = (ROW_MAX * p.k).toNumber();
        for (var j = 0; j < values.size(); j += 1) {
            var w = p.dc.getTextWidthInPixels(values[j], probe);
            if (w > 0 && ROW_WIDTH[j] * p.k * 100 / w < size) {
                size = (ROW_WIDTH[j] * p.k * 100 / w).toNumber();
            }
        }
        for (; size > 8; size -= 1) {
            var font = vector(ROW_FACE, size);
            if (font == null) {
                break;
            }
            if (p.fits(values, font, ROW_WIDTH)) {
                return font;
            }
        }
        return p.fitAll(values, ROW_FONTS, ROW_WIDTH);
    }

    function rowRules() {
        return (Graphics has :getVectorFont) ? ROW_RULES : ROW_RULES_SYSTEM;
    }

    // Heart rate large on top, pace | time | distance under icons, the lane below.
    function numbers(p as Painter, hr, pace, time, dist) as Void {
        heartRate(p, hr);
        var rules = rowRules();
        p.line(rules[0], RULE_TOP + 10, rules[0], 288);
        p.line(rules[1], RULE_TOP + 10, rules[1], 288);
        shoe(p, ROW_X[0], ICON_Y, ICON_SCALE);
        stopwatch(p, ROW_X[1], ICON_Y, ICON_SCALE);
        pin(p, ROW_X[2], ICON_Y, ICON_SCALE);
        var font = rowFont(p, [pace, time, dist]);
        p.text(ROW_X[0], ROW_Y, font, pace, Ink.CREAM);
        p.text(ROW_X[1], ROW_Y, font, time, Ink.CREAM);
        p.text(ROW_X[2], ROW_Y, font, dist, Ink.CREAM);
    }

    // Heart rate and the rules around the middle row; the pen is left on the rule colour.
    function heartRate(p as Painter, hr) as Void {
        var hrText = (hr == null) ? "--" : hr.format("%d");
        var font = hrFont(p, hrText);
        var w = p.dc.getTextWidthInPixels(hrText, font) / p.k;
        heart(p, 240 - w / 2 - 38, HR_Y - 6, 1.4);
        p.text(240, HR_Y, font, hrText, Ink.CREAM);
        p.pen(2, Ink.LINE);
        p.line(30, RULE_TOP, 424, RULE_TOP);
        p.line(38, 296, 416, 296);
    }

    // Before the run, where pace, time and distance would all read zero: the pairing code on
    // one line, or the account address on two (second is null for one line).
    function banner(p as Painter, hr, first, second) as Void {
        heartRate(p, hr);
        if (second == null) {
            p.text(227, 246, p.fit(first, [Graphics.FONT_LARGE, Graphics.FONT_MEDIUM, Graphics.FONT_SMALL], 380), first, Ink.CREAM);
            return;
        }
        var fonts = [Graphics.FONT_MEDIUM, Graphics.FONT_SMALL, Graphics.FONT_TINY, Graphics.FONT_XTINY];
        var font = p.fit(first, fonts, 380);
        var other = p.fit(second, fonts, 380);
        // One size for both lines: the smaller of the two fits.
        if (p.dc.getFontHeight(other) < p.dc.getFontHeight(font)) {
            font = other;
        }
        p.text(227, 228, font, first, Ink.CREAM);
        p.text(227, 266, font, second, Ink.DIM);
    }

    // A whole-kilometre (or mile) flag at design x; gold once the runner has passed it.
    function flag(p as Painter, fx, n, reached) as Void {
        var top = GROUND - 72;
        p.dc.setColor(reached ? Ink.CREAM : Ink.OFF, Graphics.COLOR_TRANSPARENT);
        p.dc.fillRectangle(p.x(fx), p.y(top), p.len(4) < 2 ? 2 : p.len(4), p.len(72));
        var cloth = [[fx + 4, top], [fx + 44, top], [fx + 36, top + 13], [fx + 44, top + 26], [fx + 4, top + 26]];
        if (reached) {
            p.poly(cloth, Ink.GOLD);
        } else {
            p.outline(cloth, 2, Ink.DIM);
        }
        p.text(fx + 21, top + 13, Graphics.FONT_XTINY, n.format("%d"), reached ? Ink.BLACK : Ink.DIM);
    }

    // The right-hand lane is shared with the lap check. Down = left, right = next.
    function progress(p as Painter, values) as Void {
        var font = vector(ROW_FACE, p.len(40));
        if (font == null) { font = Graphics.FONT_XTINY; }
        var h = p.dc.getFontHeight(font);
        var width = p.dc.getTextWidthInPixels(values[0], font);
        if (h > p.len(82) || width > p.len(148)) { return; }
        var both = width <= p.len(132) && values[1] != null && h <= p.len(42) && p.dc.getTextWidthInPixels(values[1], font) <= p.len(132);
        var y = both ? 323 : 342;
        p.box(220, 301, both ? 166 : 178, 86, Ink.BLACK);
        p.pen(4, Ink.GOLD);
        p.line(235, y - 10, 235, y + 8);
        p.line(227, y, 235, y + 8);
        p.line(243, y, 235, y + 8);
        p.text(both ? 315 : 322, y, font, values[0], Ink.GOLD);
        if (both) {
            p.pen(4, Ink.CREAM);
            p.line(231, 355, 240, 364);
            p.line(240, 364, 231, 373);
            p.text(310, 364, font, values[1], Ink.CREAM);
        }
    }

    // One cream stamp for a completed workout step.
    function stamp(p as Painter) as Void {
        p.ring(316, 352, 24, 4, Ink.CREAM);
        p.pen(6, Ink.CREAM);
        p.line(303, 352, 311, 360);
        p.line(311, 360, 327, 342);
    }

    // The gold check and confetti for the last step of today's Coach workout.
    function done(p as Painter) as Void {
        var pieces = [[-52, -30], [-40, 8], [40, -36], [54, 4], [-20, -46], [22, -50], [-58, -6], [60, -20], [-30, 28], [34, 30]];
        var colours = [Ink.GOLD, Ink.BLUE, Ink.CREAM, Ink.CORAL, Ink.GREEN];
        for (var i = 0; i < pieces.size(); i += 1) {
            var px = 306 + pieces[i][0];
            var py = 350 + pieces[i][1];
            var d = (i % 2 == 0) ? 4 : -4;
            p.poly([[px - 3 + d, py - 6], [px + 3 + d, py - 6], [px + 3 - d, py + 6], [px - 3 - d, py + 6]], colours[i % colours.size()]);
        }
        p.disc(306, 350, 30, Ink.GOLD);
        p.pen(8, Ink.BLACK);
        p.line(290, 350, 301, 361);
        p.line(301, 361, 322, 336);
    }

    // A chain link, crossed out when the watch is not getting through to the Coach.
    function link(p as Painter, cx, cy, broken) as Void {
        p.ring(cx - 6, cy, 7, 2.6, Ink.DIM);
        p.ring(cx + 6, cy, 7, 2.6, Ink.DIM);
        if (broken) {
            p.pen(3, Ink.CORAL);
            p.line(cx - 13, cy + 11, cx + 13, cy - 11);
        }
    }

    // Three dots, one more lit each second, while the watch is asking for a code.
    function waiting(p as Painter, cx, cy, tick) as Void {
        for (var i = 0; i < 3; i += 1) {
            p.disc(cx - 14 + i * 14, cy, 4, (i <= tick % 3) ? Ink.CREAM : Ink.OFF);
        }
    }
}

// Shape noise for the scenes (Scene): the same value every time object n of a layer is drawn.
module Trail {
    // Noise in [0, 1) for integer n and seed.
    function noise(n, seed) {
        var v = (n * 7919 + seed * 104729) % 10007;
        if (v < 0) {
            v += 10007;
        }
        return v / 10007.0;
    }
}
