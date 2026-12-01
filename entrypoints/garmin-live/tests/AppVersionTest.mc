import Toybox.Application;
import Toybox.Lang;
import Toybox.Test;

(:test)
function theSettingsShowTheVersionOnTheWatch(logger) {
    Application.Properties.setValue(AppVersion.KEY, "");
    AppVersion.save();
    Test.assert(AppVersion.NAME.equals(Application.Properties.getValue(AppVersion.KEY)));
    Application.Properties.setValue(AppVersion.KEY, "0.9.9"); // what an earlier build saved
    AppVersion.save();
    Test.assert(AppVersion.NAME.equals(Application.Properties.getValue(AppVersion.KEY)));
    return true;
}
