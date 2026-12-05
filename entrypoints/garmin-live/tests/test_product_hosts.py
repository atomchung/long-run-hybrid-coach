"""The two issuing hosts of a test field must both be explicit."""
import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("field_build", ROOT / "build.py")
build = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(build)


class TestProductHosts(unittest.TestCase):
    source = (ROOT / "source" / "Server.mc").read_text()

    def test_full_only_test_build_disables_plugin_and_legacy_credentials(self):
        result = build.with_test_servers(self.source, "https://full.example.com", None)
        self.assertIn('PLUGIN_SERVER = ""', result)
        self.assertIn("ALLOW_LEGACY_FULL = false", result)
        self.assertNotIn("paceandstaystrong.com", result)

    def test_each_test_product_gets_its_own_host(self):
        result = build.with_test_servers(self.source, "https://full.example.com", "https://plugin.example.com")
        self.assertIn('COACH_SERVER = "https://full.example.com"', result)
        self.assertIn('PLUGIN_SERVER = "https://plugin.example.com"', result)
        self.assertNotIn("paceandstaystrong.com", result)

    def test_production_and_shared_hosts_are_refused_in_test_builds(self):
        for full, plugin in [
            ("https://mcp.paceandstaystrong.com", None),
            ("https://full.example.com", "https://OAI-PLUGIN.paceandstaystrong.com.:443"),
            ("https://full.example.com", "https://FULL.example.com:443"),
        ]:
            with self.subTest(full=full, plugin=plugin), self.assertRaises(ValueError):
                build.with_test_servers(self.source, full, plugin)
