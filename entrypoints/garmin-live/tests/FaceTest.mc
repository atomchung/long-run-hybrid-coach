import Toybox.Graphics;
import Toybox.Lang;
import Toybox.System;
import Toybox.Test;

// A Painter for this watch's full page, on a small offscreen bitmap: a text's width does
// not depend on the size of what it is measured on.
function pagePainter() {
    var bitmap = Graphics.createBufferedBitmap({:width => 8, :height => 8}).get();
    return new Painter(bitmap.getDc(), System.getDeviceSettings().screenWidth);
}

// Pace, time and distance share one size that keeps each inside its cell, so a timer past
// the hour never reaches the rules beside it, up to the widest values the row shows, and
// heart rate stays the largest number on the page.
(:test)
function theMiddleRowSharesOneSizeThatKeepsClearOfTheRules(logger) {
    var x = Face.ROW_X;
    var w = Face.ROW_WIDTH;
    var rules = Face.ROW_RULES;
    var drawn = Face.rowRules();
    // At least 7 units between each cell's budget and the rule beside it.
    Test.assert(x[0] + w[0] / 2 + 7 <= rules[0] && x[1] - w[1] / 2 - 7 >= rules[0]);
    Test.assert(x[1] + w[1] / 2 + 7 <= rules[1] && x[2] - w[2] / 2 - 7 >= rules[1]);
    var p = pagePainter();
    // Every watch with vector fonts has the condensed face this row is designed for. On the
    // others the row falls back to system fonts, which fit but are smaller.
    Test.assert((Face.vector(Face.ROW_FACE, 50) != null) == (Graphics has :getVectorFont));
    var hr = Graphics.getFontAscent(Face.hrFont(p, "188"));
    var rows = [["5:35", "26:41", "4.72"], ["5:35", "59:59", "10.25"], ["5:35", "1:02:18", "10.25"],
        ["--:--", "9:59:59", "99.99"]];
    var sizes = [-1, -1, -1, -1];
    for (var i = 0; i < rows.size(); i += 1) {
        var font = Face.rowFont(p, rows[i]);
        sizes[i] = Graphics.getFontAscent(font);
        var fits = true;
        var line = "ascent " + sizes[i] + " (heart rate " + hr + "):";
        for (var j = 0; j < rows[i].size(); j += 1) {
            var width = p.dc.getTextWidthInPixels(rows[i][j], font);
            line += " " + rows[i][j] + " " + width + "/" + (w[j] * p.k).toNumber();
            // The smallest system font may be wider than its budget: it still keeps 4 units off the rules.
            var half = width / p.k / 2;
            fits = fits && (width <= w[j] * p.k || !(Graphics has :getVectorFont))
                && (j == 0 || x[j] - half - 4 >= drawn[j - 1]) && (j == 2 || x[j] + half + 4 <= drawn[j]);
        }
        logger.debug(line);
        Test.assert(fits);
    }
    // A longer row never gets a larger size than a shorter one, and none reaches heart rate.
    Test.assert(sizes[0] >= sizes[1] && sizes[1] >= sizes[2] && sizes[2] >= sizes[3] && sizes[3] > 0);
    Test.assert(sizes[0] < hr);
    return true;
}

// check_devices.py reads this line to know which watch the simulator ran the tests on.
(:test)
function theRunNamesItsWatch(logger) {
    System.println("WATCH " + System.getDeviceSettings().partNumber);
    return true;
}
