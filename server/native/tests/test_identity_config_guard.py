import unittest

from taskonaut.identity_config_guard import LegacyConfigurationError, reject_legacy_configuration


class IdentityConfigGuardTests(unittest.TestCase):
    def test_new_install_and_unrelated_keys_are_allowed(self):
        reject_legacy_configuration({}, {"TASKONAUT_DATABASE_URL": "postgresql://example", "DATA_DIR": ".data"})

    def test_old_or_mixed_keys_rejected_without_echoing_values(self):
        for environment, dotenv in (({"MOYAI_DATABASE_URL": "private-value"}, {}),
                                    ({}, {"moyai_database_url": "private-value"}),
                                    ({"TASKONAUT_DATABASE_URL": "x"}, {"MOYAI_DATABASE_URL": "private-value"})):
            with self.subTest(environment_keys=list(environment), dotenv_keys=list(dotenv)):
                with self.assertRaises(LegacyConfigurationError) as raised:
                    reject_legacy_configuration(environment, dotenv)
                self.assertNotIn("private-value", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
