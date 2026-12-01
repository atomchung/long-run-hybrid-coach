import Toybox.Application;
import Toybox.Lang;
import Toybox.WatchUi;

// "Show pairing code on the watch". Off, an unpaired field shows no code, no dots and no
// crossed-out link, before or during a run, and asks the server for nothing, so a field
// installed for the look never asks to be paired. On, it asks for a code before the run as
// Pairing describes. A code pasted in the settings on the phone pairs either way.
//
// The same property is the switch in the Connect IQ app's settings and the one in the
// field's own menu on the watch. Once paired, the field turns it off again, so a credential
// the server later refuses does not bring the code back unasked. Only the foreground can do
// that: a background process cannot save a property.
module CodeSetting {
    const KEY = "showPairingCode";

    function on() {
        try {
            return Application.Properties.getValue(KEY) == true;
        } catch (error) {
            return false;
        }
    }

    function set(value as Lang.Boolean) as Void {
        try {
            Application.Properties.setValue(KEY, value);
        } catch (error) {
            // A property this build cannot save leaves the switch as it was.
        }
    }
}

// The field's settings on the watch, opened from the run's menu while Run is open: the one
// switch, read again each second by the field.
class CodeSettingMenu extends WatchUi.Menu2 {
    function initialize() {
        Menu2.initialize({:title => Rez.Strings.AppName});
        addItem(new WatchUi.ToggleMenuItem(Rez.Strings.ShowCodeTitle, null, CodeSetting.KEY, CodeSetting.on(), null));
    }
}

class CodeSettingDelegate extends WatchUi.Menu2InputDelegate {
    function initialize() {
        Menu2InputDelegate.initialize();
    }

    function onSelect(item as WatchUi.MenuItem) as Void {
        if (item instanceof WatchUi.ToggleMenuItem) {
            CodeSetting.set(item.isEnabled());
            WatchUi.requestUpdate();
        }
    }
}
