import test_provider_catalog
import unittest

class SelectionTests(unittest.TestCase):
    def setUp(self):
        fixture=test_provider_catalog.CatalogTests(); fixture.setUp(); self.addCleanup(fixture.doCleanups)
        self.cat=fixture.cat
        self.cat.update_model('m',name='Model',api_model_id='model-api',complexity_level='L1',context_window_tokens=100,max_output_tokens=20,capabilities=['text'])
        self.cat.set_provider_state('p',active=True); self.cat.set_model_state('m',active=True)
        self.cat.set_verified('provider','p',True); self.cat.set_verified('model','m',True)
    def select(self, tokens=(10,5,0,0,0), **kw): return self.cat.select_candidates('L1',tokens,**kw)
    def test_unknown(self): self.assertEqual(self.select()['rejected'][0]['reason'],'unknown_or_invalid_cost')
    def test_estimate_keeps_token_categories_disjoint(self):
        self.cat.set_tariff('m', (10, 20, 30, 40, 50), '1')
        # Rates are per thousand tokens; input, output, cache read, cache write and
        # reasoning are billed separately.
        million = 1_000_000
        self.assertEqual(self.cat.estimate('m', (million,) * 5)['max_cost_kopecks'], 150_000)
        # Reasoning is not folded into output twice.
        self.assertEqual(
            self.cat.estimate('m', (0, million, 0, 0, million))['max_cost_kopecks'], 70_000)

    def test_free(self):
        self.cat.set_tariff('m',[0]*5); r=self.select(capabilities=['text']); self.assertEqual(r['candidates'][0]['model_id'],'m'); self.assertFalse(r['execution_allowed'])
    def test_paid(self):
        self.cat.set_tariff('m',[1000]*5); self.assertEqual(self.select()['rejected'][0]['reason'],'cost_limit')
    def test_context(self): self.assertEqual(self.select((90,20,0,0,0))['rejected'][0]['reason'],'context_limit')
    def test_capability(self): self.assertEqual(self.select(capabilities=['vision'])['rejected'][0]['reason'],'missing_capability')
    def test_edit_invalidates(self):
        self.cat.update_provider('p',name='Changed',protocol='builtin'); self.assertEqual(self.select()['rejected'][0]['reason'],'unverified')
    def test_disabled(self):
        self.cat.set_provider_state('p',active=False); self.assertEqual(self.select()['rejected'][0]['reason'],'inactive')
    def test_bad_tokens(self):
        with self.assertRaises(ValueError): self.select((True,0,0,0,0))

    def test_metered_quote_requires_all_bounds_and_uses_pinned_version(self):
        self.cat.update_provider('p', name='Provider', protocol='builtin',
                                 daily_limit_kopecks=100, individual_limit_kopecks=100)
        self.cat.set_verified('provider','p',True)
        self.cat.set_verified('model','m',True)
        version = self.cat.set_metered_tariff('m', {
            'tokens:input': (2, 1), 'tokens:output': (1, 1),
            'tokens:cache_read': (1, 1), 'tokens:reasoning': (2, 1),
            'units:compute': (2, 1),
        }, '1.5')
        tokens = (8, 4, 2, 0, 1)
        self.assertEqual(self.select(tokens, max_cost_kopecks=100)['rejected'][0]['reason'],
                         'unknown_or_invalid_cost')
        quote = self.select(tokens, max_cost_kopecks=100, additional_usage={'units:compute': 2},
                            projected_usage={'tokens:input': 8, 'tokens:output': 2,
                                             'tokens:cache_read': 1, 'tokens:reasoning': 0,
                                             'units:compute': 1})
        candidate = quote['candidates'][0]
        self.assertEqual(candidate['max_cost_kopecks'], 42)
        self.assertEqual(candidate['projected_cost_kopecks'], 32)
        self.assertEqual(candidate['tariff_version'], f'metered:{version}')
        self.cat.set_metered_tariff('m', {'tokens:input': (0, 1)})
        self.assertEqual(self.select(tokens, max_cost_kopecks=100)['rejected'][0]['reason'],
                         'unknown_or_invalid_cost')
        with self.assertRaises(ValueError):
            self.select(tokens, additional_usage={'tokens:input': 1})
