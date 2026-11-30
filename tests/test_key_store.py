import unittest

from router_mcp.key_store import KeyStore, KeyStoreUnavailableError


class KeyStoreTests(unittest.TestCase):
    def test_unavailable_and_fail_closed(self):
        store = KeyStore()
        self.assertFalse(store.is_available())
        self.assertFalse(store.has_key("provider"))
        with self.assertRaises(KeyStoreUnavailableError):
            store.save_key("provider", "secret-value")
        with self.assertRaises(KeyStoreUnavailableError):
            store.get_key("provider")
        with self.assertRaises(KeyStoreUnavailableError):
            store.delete_key("provider")

    def test_plaintext_state_is_not_kept(self):
        store = KeyStore()
        with self.assertRaises(KeyStoreUnavailableError):
            store.save_key("provider", "secret-value")
        self.assertFalse(hasattr(store, "_store"))


if __name__ == "__main__":
    unittest.main()
