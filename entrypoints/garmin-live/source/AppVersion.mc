import Toybox.Application;
import Toybox.Lang;

// The version of this build, shown read-only as the last row of the field's settings in the
// Connect IQ app. The store page names the newest version uploaded, not the one on the watch,
// so this row is where the athlete sees which version the watch runs. build.py writes a
// package's --version here, as it does into manifest.xml; the two start equal.
//
// The field saves it each time its foreground starts, because a property's stored value
// outlives a new build on the watch: a value in properties.xml would keep showing the version
// first installed. A watch still on a build without this row leaves it empty. Only the
// foreground saves it: a background process cannot save a property.
module AppVersion {
    const NAME = "1.0.0";
    const KEY = "appVersion";

    function save() as Void {
        try {
            if (!NAME.equals(Application.Properties.getValue(KEY))) {
                Application.Properties.setValue(KEY, NAME);
            }
        } catch (error) {
            // A property this build cannot save leaves the row as it was.
        }
    }
}
