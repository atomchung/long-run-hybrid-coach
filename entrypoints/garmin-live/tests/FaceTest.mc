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

function rowFontIndex(font) {
    for (var i = 0; i < Face.ROW_FONTS.size(); i += 1) {
        if (Face.ROW_FONTS[i] == font) {
            return i;
        }
    }
    return -1;
}

// Pace, time and distance share one size that keeps each inside its cell, so a timer past
// the hour never reaches the rules beside it, up to the widest values the row shows.
(:test)
function theMiddleRowSharesOneSizeThatKeepsClearOfTheRules(logger) {
    var x = Face.ROW_X;
    var w = Face.ROW_WIDTH;
    var rules = Face.ROW_RULES;
    // At least 11 units between each cell's budget and the rule beside it.
    Test.assert(x[0] + w[0] / 2 + 11 <= rules[0] && x[1] - w[1] / 2 - 11 >= rules[0]);
    Test.assert(x[1] + w[1] / 2 + 11 <= rules[1] && x[2] - w[2] / 2 - 11 >= rules[1]);
    var p = pagePainter();
    var rows = [["5:35", "26:41", "4.72"], ["5:35", "59:59", "10.25"], ["5:35", "1:02:18", "10.25"],
        ["--:--", "9:59:59", "99.99"]];
    var sizes = [-1, -1, -1, -1];
    for (var i = 0; i < rows.size(); i += 1) {
        var font = Face.rowFont(p, rows[i]);
        sizes[i] = rowFontIndex(font);
        var line = "font " + sizes[i] + ":";
        for (var j = 0; j < rows[i].size(); j += 1) {
            var width = p.dc.getTextWidthInPixels(rows[i][j], font);
            line += " " + rows[i][j] + " " + width + "/" + (w[j] * p.k).toNumber();
            Test.assert(width <= w[j] * p.k);
        }
        logger.debug(line);
    }
    // A longer row never gets a larger size than a shorter one.
    Test.assert(sizes[0] >= 0 && sizes[0] <= sizes[1] && sizes[1] <= sizes[2] && sizes[2] <= sizes[3]);
    return true;
}
