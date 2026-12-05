import Toybox.Application;
import Toybox.Lang;

// A credential is valid only on the origin that issued it. Store the tuple in one write.
(:background)
module WatchBinding {
    const KEY = "watchBinding";

    function make(origin, credential, label, since) {
        if (!(label instanceof Lang.String) || label.length() == 0) { label = null; }
        return {"origin" => origin, "credential" => credential, "account" => label, "since" => since};
    }

    function read() {
        var binding = Application.Storage.getValue(KEY);
        if (binding != null) {
            if (binding instanceof Lang.Dictionary && binding["credential"] instanceof Lang.String
                    && (COACH_SERVER.equals(binding["origin"])
                        || (PLUGIN_SERVER.length() > 0 && PLUGIN_SERVER.equals(binding["origin"])))) {
                return binding;
            }
            return null;
        }
        // All installations predating product selection paired with the full service.
        var legacy = Application.Storage.getValue("credential");
        if (ALLOW_LEGACY_FULL && legacy instanceof Lang.String && legacy.length() > 0) {
            return make(COACH_SERVER, legacy, Application.Storage.getValue("account"), null);
        }
        return null;
    }

    function save(binding) as Void {
        Application.Storage.setValue(KEY, binding);
        Application.Storage.deleteValue("credential");
        Application.Storage.deleteValue("account");
    }

    function forget() as Void {
        Application.Storage.deleteValue("credential");
        Application.Storage.deleteValue("account");
        Application.Storage.deleteValue(KEY);
    }
}
