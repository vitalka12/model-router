import unittest

from src.provider_adapters import AdapterConfigurationError, validate_endpoint


class ProviderEndpointSafetyTests(unittest.TestCase):
    def test_non_unicast_literals_are_refused_without_resolving_dns(self):
        for endpoint in ("https://224.0.0.1/v1", "https://[ff02::1]/v1", "https://[ff0e::1]/v1"):
            with self.subTest(endpoint=endpoint), self.assertRaises(AdapterConfigurationError):
                validate_endpoint("openai_compatible", endpoint)

    def test_only_explicit_ollama_loopback_exception(self):
        endpoint = "http://127.0.0.1:11434"
        self.assertEqual(validate_endpoint("ollama", endpoint, allow_local=True), endpoint)
        with self.assertRaises(AdapterConfigurationError):
            validate_endpoint("openai_compatible", endpoint, allow_local=True)
