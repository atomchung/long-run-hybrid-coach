"""The Connect IQ beta build: its own app id, only the chosen watches, and a name that says Beta."""

import importlib.util
from pathlib import Path
import unittest
import unittest.mock

ROOT = Path(__file__).resolve().parents[1] / "entrypoints" / "garmin-live"
_SPEC = importlib.util.spec_from_file_location("garmin_live_build", ROOT / "build.py")
build = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(build)


class BetaBuildTest(unittest.TestCase):
    def test_beta_manifest_swaps_the_app_id_and_lists_only_the_chosen_watches(self):
        text = (ROOT / "manifest.xml").read_text(encoding="utf-8")
        beta = build.beta_manifest(text, ["fr57042mm", "fr57047mm"])
        self.assertIn(f'id="{build.BETA_APP_ID}"', beta)
        self.assertNotIn(build.STORE_APP_ID, beta)
        products = beta[beta.find("<iq:products>"):beta.find("</iq:products>")]
        self.assertEqual(products.count("<iq:product "), 2)
        self.assertIn('id="fr57047mm"', products)
        # Everything else in the manifest -- permissions, languages, API level -- is unchanged.
        self.assertEqual(text[text.find("</iq:products>"):], beta[beta.find("</iq:products>"):])

    def test_the_beta_id_differs_from_the_store_id(self):
        self.assertNotEqual(build.BETA_APP_ID, build.STORE_APP_ID)
        self.assertEqual(len(build.BETA_APP_ID), 32)

    def test_beta_name_says_beta_in_every_language(self):
        for strings in ROOT.glob("resources*/strings/strings.xml"):
            renamed = build.beta_name(strings.read_text(encoding="utf-8"))
            self.assertIn("PacePal Run Beta</string>", renamed)

    def test_a_package_version_replaces_the_manifest_version_only(self):
        text = (ROOT / "manifest.xml").read_text(encoding="utf-8")
        versioned = build.with_version(text, "1.0.7")
        self.assertIn('version="1.0.7">', versioned)
        self.assertEqual(versioned.count('version="1.0.7"'), 1)
        self.assertIn('version="3"', versioned)  # the manifest schema version is untouched
        with self.assertRaises(ValueError):
            build.with_version(text, "1.0")

    def test_the_version_the_settings_show_follows_the_package_version(self):
        stamp = (ROOT / "source" / "AppVersion.mc").read_text(encoding="utf-8")
        manifest = (ROOT / "manifest.xml").read_text(encoding="utf-8")
        # Unversioned builds show the manifest's own version.
        named = build.APP_VERSION.findall(stamp)
        self.assertEqual(len(named), 1)
        self.assertIn(f'version="{named[0]}">', manifest)
        self.assertEqual(build.APP_VERSION.findall(build.with_app_version(stamp, "1.0.7")), ["1.0.7"])
        with self.assertRaises(ValueError):
            build.with_app_version(stamp, "1.0")
        with self.assertRaises(ValueError):
            build.with_app_version("module AppVersion {}", "1.0.7")

    def test_beta_refuses_a_watch_the_manifest_does_not_list(self):
        with self.assertRaises(SystemExit):
            with unittest.mock.patch("sys.argv", ["build.py", "--beta", "--device", "fr570", "--output-dir", "/tmp/x"]):
                with unittest.mock.patch("sys.stderr"):
                    build.main()

    def test_beta_cannot_be_combined_with_the_store_package(self):
        with self.assertRaises(SystemExit):
            with unittest.mock.patch("sys.argv", ["build.py", "--beta", "--package", "--output-dir", "/tmp/x"]):
                with unittest.mock.patch("sys.stderr"):
                    build.main()

    def test_a_test_deployment_names_its_own_connector_url_in_the_settings(self):
        text = (ROOT / "resources" / "settings" / "properties.xml").read_text(encoding="utf-8")
        moved = build.with_connector(text, "https://staging.example.com")
        self.assertIn(">https://staging.example.com/mcp<", moved)
        self.assertNotIn("mcp.paceandstaystrong.com", moved)
        with self.assertRaises(ValueError):
            build.with_connector(moved, "https://other.example.com")

    def test_a_manifest_without_the_store_id_is_refused(self):
        with self.assertRaises(ValueError):
            build.beta_manifest("<iq:products></iq:products>", ["fr57047mm"])


if __name__ == "__main__":
    unittest.main()
