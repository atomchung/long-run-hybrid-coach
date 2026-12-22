import Toybox.Graphics;
import Toybox.Lang;
import Toybox.Math;

// The scenes behind the cyclops, one per speed form (Ride): the trail while running, a street
// for the scooter, a road for the box car, and the night sky for the cape. Like the PacePal
// face, each is one ground line, a few things on it and black around them; what is far off is
// a flat, dark silhouette, so the cyclops is the only bright, detailed thing in the lane.
//
// Drawn in the running field's 454 design space with the ground at Face.GROUND, scrolling left
// by g, the distance run in design pixels; farther layers move a fraction of it. Every
// repeating thing is spaced more than twice its one-second shift apart, or at one frame a
// second the eye reads it as moving backwards.
module Scene {
    const FAR = 0x2A251E;
    const MID = 0x4A443B;
    const WINDOW = 0x8A6F3C;

    // v modulo period, for scroll positions that can be large or negative.
    function wrap(v, period) {
        return v - RunMath.floorDiv(v, period) * period;
    }

    // Low round hills, h0 to h0 + hSpan high. Their lower halves are covered by ground().
    function hills(p as Painter, g, f, period, h0, hSpan, colour, seed) as Void {
        var shift = g * f;
        p.dc.setColor(colour, Graphics.COLOR_TRANSPARENT);
        for (var k = RunMath.floorDiv(shift - 200, period); k <= RunMath.floorDiv(shift + 700, period); k += 1) {
            p.dc.fillEllipse(p.x(k * period - shift), p.y(Face.GROUND), p.len(118 + 38 * Trail.noise(k, seed + 1)),
                p.len(h0 + hSpan * Trail.noise(k, seed)));
        }
    }

    // The ground line with black under it.
    function ground(p as Painter) as Void {
        p.box(-20, Face.GROUND, 500, 90, Ink.BLACK);
        p.pen(3, Ink.CREAM);
        p.line(-20, Face.GROUND, 480, Face.GROUND);
    }

    function pine(p as Painter, x, h) as Void {
        var b = Face.GROUND;
        var w = h * 0.3;
        p.poly([[x, b - h], [x + w * 0.6, b - h * 0.62], [x + w * 0.32, b - h * 0.62], [x + w * 0.85, b - h * 0.36],
                [x + w * 0.45, b - h * 0.36], [x + w, b - h * 0.1], [x - w, b - h * 0.1], [x - w * 0.45, b - h * 0.36],
                [x - w * 0.85, b - h * 0.36], [x - w * 0.32, b - h * 0.62], [x - w * 0.6, b - h * 0.62]], MID);
        p.box(x - 1.5, b - h * 0.12, 3, h * 0.12, MID);
    }

    // Running: far hills, pairs of pines, and the face's stones and grass going by underfoot.
    function trail(p as Painter, g) as Void {
        var G = Face.GROUND;
        hills(p, g, 0.1, 210, 26, 20, FAR, 7);
        var shift = g * 0.4;
        for (var k = RunMath.floorDiv(shift - 100, 190); k <= RunMath.floorDiv(shift + 560, 190); k += 1) {
            var x = k * 190 - shift + 40 * Trail.noise(k, 3);
            pine(p, x, 44 + 12 * Trail.noise(k, 4));
            pine(p, x + 27, 30 + 8 * Trail.noise(k, 5));
        }
        ground(p);
        for (var q = -230 - wrap(g, 230); q < 540; q += 230) {
            p.poly([[q + 60, G + 27], [q + 64, G + 17], [q + 75, G + 15], [q + 82, G + 27]], Ink.NEAR);
            p.pen(2.4, Ink.NEAR);
            p.line(q + 170, G + 26, q + 174, G + 18);
            p.line(q + 174, G + 18, q + 178, G + 26);
            p.line(q + 178, G + 26, q + 182, G + 18);
            p.line(q + 182, G + 18, q + 186, G + 26);
        }
    }

    // The scooter: a skyline with a few lit windows, a street lamp now and then, and the seams
    // of the pavement.
    function street(p as Painter, g) as Void {
        var G = Face.GROUND;
        var shift = g * 0.12;
        for (var k = RunMath.floorDiv(shift - 120, 74); k <= RunMath.floorDiv(shift + 560, 74); k += 1) {
            var x = k * 74 - shift;
            var h = 28 + 38 * Trail.noise(k, 4);
            p.box(x, G - h, 52 + 18 * Trail.noise(k, 3), h, FAR);
            for (var b = 0; b < 2; b += 1) {
                if (Trail.noise(k * 7 + b, 5) > 0.35) {
                    p.box(x + 12 + b * 20, G - h + (Trail.noise(k + b, 9) > 0.5 ? 10 : 20), 6, 7, WINDOW);
                }
            }
        }
        for (var q = -400 - wrap(g * 0.6, 400); q < 560; q += 400) {
            var x = q + 330;
            p.pen(3, Ink.NEAR);
            p.line(x, G, x, G - 66);
            p.line(x, G - 66, x + 14, G - 66);
            p.disc(x + 16, G - 62, 5, Ink.GOLD);
        }
        ground(p);
        p.pen(2, MID);
        for (var q = -200 - wrap(g, 200); q < 520; q += 200) {
            p.line(q, G + 8, q - 8, G + 24);
        }
    }

    // The box car: two ranges of hills, and the centre line rushing past faster than the ground.
    function road(p as Painter, g) as Void {
        hills(p, g, 0.06, 190, 40, 26, FAR, 17);
        hills(p, g, 0.18, 300, 20, 14, MID, 27);
        ground(p);
        p.pen(4, Ink.NEAR);
        for (var q = -420 - wrap(g * 1.4, 420); q < 560; q += 420) {
            p.line(q, Face.GROUND + 20, q + 80, Face.GROUND + 20);
        }
    }

    // The cape: stars and the moon falling past, nearer stars faster, so the cyclops reads as
    // rising.
    function space(p as Painter, g) as Void {
        for (var n = 0; n < 24; n += 1) {
            var depth = 0.25 + 0.75 * Trail.noise(n, 65);
            var x = Trail.noise(n, 61) * 560 - 50 - wrap(g * 0.04, 560);
            if (x < -60) {
                x += 560;
            }
            var y = wrap(Trail.noise(n, 62) * 190 + g * 0.55 * depth, 190) + 290;
            p.disc(x, y, 1.0 + 1.8 * depth, n % 3 == 0 ? Ink.CREAM : Ink.NEAR);
        }
        var my = wrap(g * 0.2 + 80, 300) + 270;
        p.disc(348, my, 17, Ink.CREAM);
        p.disc(357, my - 6, 15, Ink.BLACK);
    }
}
