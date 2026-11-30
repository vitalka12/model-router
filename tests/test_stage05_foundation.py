import unittest
from src.provider_adapters import validate_endpoint, AdapterConfigurationError
from src.tariff import calculate_cost, calculate_metered_cost, separate_inclusive_tokens, UnknownTariffError
from src.secret_store import SecretStore, SecretStoreUnavailableError
class Foundation(unittest.TestCase):
    def test_rounding(self): self.assertEqual(calculate_cost([1]*5,[1]*5,'1.5'),1)
    def test_unknown(self):
        with self.assertRaises(UnknownTariffError): calculate_cost([None,0,0,0,0],[0]*5)
    def test_invalid(self):
        for v in (-1,True,1.5):
            with self.assertRaises(ValueError): calculate_cost([1]*5,[v]*5)
    def test_zero(self): self.assertEqual(calculate_cost([0]*5,[100]*5),0)
    def test_metered_rates_use_explicit_units_and_round_once(self):
        tariff = {"input": (1, 1000), "compute": (5, 2)}
        self.assertEqual(calculate_metered_cost(tariff, {"input": 500, "compute": 1}), 3)
        with self.assertRaises(UnknownTariffError):
            calculate_metered_cost(tariff, {"input": 500, "compute": None})
        with self.assertRaises(UnknownTariffError):
            calculate_metered_cost(tariff, {"input": 500})

    def test_inclusive_token_parts_are_not_counted_twice(self):
        usage = separate_inclusive_tokens(100, 50, cache_read=20, cache_write=5, reasoning=10)
        self.assertEqual(usage, {"input": 75, "output": 40, "cache_read": 20,
                                 "cache_write": 5, "reasoning": 10})
        with self.assertRaises(ValueError):
            separate_inclusive_tokens(10, 50, cache_read=8, cache_write=5, reasoning=10)

    def test_url(self):
        self.assertEqual(validate_endpoint('openai_compatible','https://example.com/v1'),'https://example.com/v1')
        for url in ('http://example.com','https://127.0.0.1','https://user:pass@example.com','https://example.com?key=x','https://169.254.169.254'):
            with self.assertRaises(AdapterConfigurationError): validate_endpoint('openai_compatible',url)
    def test_local(self): self.assertEqual(validate_endpoint('ollama','http://localhost:11434',allow_local=True),'http://localhost:11434')
    def test_secret(self):
        s=SecretStore(); self.assertFalse(s.has_secret('ref_fake'))
        with self.assertRaises(SecretStoreUnavailableError): s.save_secret('p','dummy')
