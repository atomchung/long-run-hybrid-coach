import Toybox.Graphics;
import Toybox.Lang;
import Toybox.Math;

// The scenes behind the cyclops, one per speed form (Ride): the trail while running, a street
// for the scooter, a road for the box car, and the stars for the cape. Each is drawn in the
// running field's 454 design space with the ground at Face.GROUND, and scrolls left by g, the
// distance run in design pixels; farther layers move a fraction of it. Every repeating thing is
// spaced more than twice its one-second shift apart, or at one frame a second the eye reads it
// as moving backwards.
module Scene {
    const HILL = 0x5A5246;
    const HILL_LIGHT = 0x6B6253;
    const BUSH = 0x2A251E;
    const PLANET = 0x3A332A;
    // The pine strip (the PacePal face's own, drawn larger) and where its trees start in it.
    const PINE_PERIOD = 636;
    const PINE_X = 77;
    const PINE_H = 71;

    // v modulo period, for scroll positions that can be large or negative.
    function wrap(v, period) {
        return v - RunMath.floorDiv(v, period) * period;
    }

    // One hill's ridge from foot to foot: [x as a fraction of the half-width, height as a
    // fraction of the peak], with a shoulder on the way up and a dip and a hump on the way down.
    const RIDGE = [[-1.0, 0.0], [-0.7, 0.3], [-0.55, 0.38], [-0.38, 0.55], [-0.2, 0.8], [-0.08, 0.88],
                   [0.0, 1.0], [0.1, 0.93], [0.24, 0.74], [0.38, 0.68], [0.52, 0.52], [0.7, 0.3], [1.0, 0.0]];
    const PEAK = 6;

    // A row of hills standing on base, scrolled by g times f. Each is black inside, so it hides
    // the hills behind it, and is shaded on the side away from the light with strokes running
    // down and to the left from the ridge, in the woodcut hatching of the face's pines.
    function hills(p as Painter, g, f, base, colour, period, seedH, seedW, h0, hSpan, w0, wSpan) as Void {
        var shift = g * f;
        for (var k = RunMath.floorDiv(shift - 200, period); k <= RunMath.floorDiv(shift + 700, period); k += 1) {
            var x = k * period - shift;
            var h = h0 + hSpan * Trail.noise(k, seedH);
            var w = w0 + wSpan * Trail.noise(k, seedW);
            var pts = new [RIDGE.size()];
            for (var n = 0; n < RIDGE.size(); n += 1) {
                pts[n] = [x + RIDGE[n][0] * w, base - RIDGE[n][1] * h];
            }
            p.poly(pts, Ink.BLACK);
            p.pen(2.0, HILL_LIGHT);
            var i = PEAK;
            for (var s = x + 5; s < x + w * 0.9; s += 7) {
                while (pts[i + 1][0] < s) {
                    i += 1;
                }
                var a = pts[i];
                var b = pts[i + 1];
                var top = a[1] + (b[1] - a[1]) * (s - a[0]) / (b[0] - a[0]) + 4;
                var drop = (base - top) * 0.75;
                if (drop > 3) {
                    p.line(s, top, s - drop * 0.45, top + drop);
                }
            }
            p.pen(2.2, colour);
            for (var n = 1; n < pts.size(); n += 1) {
                p.line(pts[n - 1][0], pts[n - 1][1], pts[n][0], pts[n][1]);
            }
        }
    }

    function pines(p as Painter, bitmap, g, f, bottom) as Void {
        var off = wrap(g * f, PINE_PERIOD);
        for (var k = 0; k <= 1; k += 1) {
            p.dc.drawBitmap(p.x(PINE_X - off + k * PINE_PERIOD), p.y(bottom - PINE_H), bitmap);
        }
    }

    // Running: far hills, the face's hatched pines at half the ground's speed, the trail line,
    // and stones, grass and pebbles at the ground's speed.
    function trail(p as Painter, g, pineBitmap) as Void {
        var G = Face.GROUND;
        hills(p, g, 0.12, G - 2, HILL, 170, 7, 8, 30, 22, 70, 30);
        pines(p, pineBitmap, g, 0.5, G + 4);
        p.pen(3, Ink.CREAM);
        p.line(-20, G, 480, G);
        for (var q = -160 - wrap(g, 210); q < 540; q += 210) {
            p.poly([[q + 150, G + 30], [q + 154, G + 20], [q + 165, G + 18], [q + 172, G + 30]], Ink.NEAR);
            p.pen(2.6, Ink.NEAR);
            p.line(q + 240, G + 30, q + 243, G + 22);
            p.line(q + 243, G + 22, q + 247, G + 30);
            p.line(q + 247, G + 30, q + 250, G + 24);
            p.line(q + 250, G + 24, q + 254, G + 30);
            p.dc.setColor(Ink.NEAR, Graphics.COLOR_TRANSPARENT);
            p.dc.fillEllipse(p.x(q + 318), p.y(G + 26), p.len(6), p.len(3));
        }
    }

    // The scooter: outlined buildings far off, a bush and a lamp post now and then, and the
    // seams of the pavement going by.
    function street(p as Painter, g) as Void {
        var G = Face.GROUND;
        var shift = g * 0.12;
        for (var k = RunMath.floorDiv(shift - 200, 86); k <= RunMath.floorDiv(shift + 700, 86); k += 1) {
            var x = k * 86 - shift;
            var w = 46 + 30 * Trail.noise(k, 3);
            var h = 40 + 48 * Trail.noise(k, 4);
            p.rect(x, G - 2 - h, w, h, 2, HILL);
            var rows = ((h - 8) / 16).toNumber();
            for (var a = 0; a < 3; a += 1) {
                for (var b = 0; b < rows; b += 1) {
                    if (Trail.noise(k * 31 + a * 7 + b, 5) > 0.55) {
                        p.box(x + 7 + a * 13, G - h + 6 + b * 16, 5, 6, HILL_LIGHT);
                    }
                }
            }
        }
        for (var q = -260 - wrap(g * 0.6, 260); q < 560; q += 260) {
            p.disc(q + 70, G - 14, 20, BUSH);
            p.disc(q + 96, G - 12, 16, BUSH);
            p.pen(2, Ink.NEAR);
            p.dc.drawArc(p.x(q + 70), p.y(G - 14), p.len(20), Graphics.ARC_COUNTER_CLOCKWISE, 0, 180);
        }
        for (var q = -560 - wrap(g * 0.6, 560); q < 600; q += 560) {
            var x = q + 330;
            p.pen(4, Ink.CREAM);
            p.line(x, G, x, G - 98);
            p.line(x, G - 98, x + 22, G - 98);
            p.disc(x + 24, G - 93, 6, Ink.CREAM);
        }
        p.pen(3, Ink.CREAM);
        p.line(-20, G, 480, G);
        p.pen(2, Ink.OFF);
        for (var q = -200 - wrap(g, 200); q < 520; q += 200) {
            p.line(q, G + 6, q - 10, G + 32);
        }
        p.line(-20, G + 34, 480, G + 34);
    }

    // The box car: hills and pines above a guardrail, power lines sagging between poles, and
    // the centre line rushing past faster than the ground.
    function road(p as Painter, g, pineBitmap) as Void {
        var G = Face.GROUND;
        hills(p, g, 0.06, G - 36, HILL_LIGHT, 150, 17, 18, 44, 34, 80, 30);
        pines(p, pineBitmap, g, 0.35, G - 30);
        var top = G - 120;
        var prev = 0.0;
        var first = true;
        for (var q = -300 - wrap(g * 0.7, 300); q < 760; q += 300) {
            var x = q + 90;
            p.pen(4, Ink.DIM);
            p.line(x, G - 4, x, top);
            p.pen(3, Ink.DIM);
            p.line(x - 14, top + 8, x + 14, top + 8);
            if (!first) {
                p.pen(1.6, Ink.NEAR);
                for (var d = -12; d <= 12; d += 24) {
                    var x0 = prev + d;
                    var y0 = top + 8;
                    for (var s = 1; s <= 4; s += 1) {
                        var t = s / 4.0;
                        var x1 = prev + d + (x - prev) * t;
                        var y1 = top + 8 + 44 * t * (1 - t);
                        p.line(x0, y0, x1, y1);
                        x0 = x1;
                        y0 = y1;
                    }
                }
            }
            prev = x;
            first = false;
        }
        p.pen(3, Ink.DIM);
        for (var q = -230 - wrap(g * 0.7, 230); q < 520; q += 230) {
            p.line(q, G - 34, q, G - 4);
        }
        p.pen(4, Ink.CREAM);
        p.line(-20, G - 32, 480, G - 32);
        p.pen(2, Ink.DIM);
        p.line(-20, G - 22, 480, G - 22);
        p.pen(3, Ink.CREAM);
        p.line(-20, G, 480, G);
        p.pen(5, Ink.CREAM);
        for (var q = -460 - wrap(g * 1.4, 460); q < 560; q += 460) {
            p.line(q, G + 21, q + 90, G + 21);
        }
        p.pen(3, Ink.DIM);
        p.line(-20, G + 42, 480, G + 42);
    }

    // The cape: stars, a ringed planet and the moon falling past, nearer stars faster, so the
    // cyclops reads as rising; three streaks trail below it.
    function space(p as Painter, g) as Void {
        for (var n = 0; n < 48; n += 1) {
            var depth = 0.25 + 0.75 * Trail.noise(n, 65);
            var x = Trail.noise(n, 61) * 560 - 50 - wrap(g * 0.04, 560);
            if (x < -60) {
                x += 560;
            }
            var y = wrap(Trail.noise(n, 62) * 230 + g * 0.55 * depth, 230) + 286;
            if (Trail.noise(n, 64) > 0.9) {
                p.pen(2, Ink.CREAM);
                p.line(x - 6, y, x + 6, y);
                p.line(x, y - 6, x, y + 6);
            } else {
                p.disc(x, y, 0.8 + 2.4 * depth, Ink.CREAM);
            }
        }
        var px = 356;
        var py = wrap(g * 0.42 + 40, 420) + 250;
        p.pen(2.4, Ink.CREAM);
        p.dc.drawEllipse(p.x(px), p.y(py), p.len(38), p.len(9));
        p.disc(px, py, 20, PLANET);
        p.ring(px, py, 20, 2, Ink.DIM);
        p.pen(2.4, Ink.CREAM);
        var ax = px + 38;
        var ay = py;
        for (var s = 1; s <= 8; s += 1) {
            var a = Math.PI * s / 8;
            var bx = px + 38 * Math.cos(a);
            var by = py + 9 * Math.sin(a);
            p.line(ax, ay, bx, by);
            ax = bx;
            ay = by;
        }
        var mx = 84;
        var my = wrap(g * 0.28 + 260, 420) + 250;
        p.disc(mx, my, 12, Ink.CREAM);
        p.disc(mx + 6, my - 4, 11, Ink.BLACK);
        p.pen(2.6, Ink.CREAM);
        p.line(168, 414, 158, 448);
        p.line(186, 428, 178, 454);
        p.line(150, 424, 143, 446);
    }
}
