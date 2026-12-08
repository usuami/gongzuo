import os, sys, unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import main, market_router

def _mock_rules():
    old = market_router.instrument_size_rules
    market_router.instrument_size_rules = lambda s: {'instId': s[:-4] + '-USDT-SWAP', 'ctVal': 0.01, 'ctValCcy': s[:-4], 'lotSz': 1.0, 'minSz': 1.0, 'tickSz': 0.0001, 'ctMult': 1.0}
    return old

class V193Tests(unittest.TestCase):
    def test_version_string_matches_main(self):
        self.assertEqual(main.app.version, main.VERSION)

    def test_rr_exactly_2r_passes_with_epsilon(self):
        # ETH 1.0% stop synthetic case from v1.9.2 testing: exact RR is 2.0,
        # but float computes 1.9999999999999842, which the old `rr < 2.0`
        # check rejected with "盈亏比 2.00 < 1:2".
        entry = 1434.21
        payload = {'symbol': 'ETHUSDT', 'side': 'LONG', 'entry': entry,
                   'stop': entry * 0.99, 'tp1': entry * 1.01, 'tp2': entry * 1.02,
                   'equity_usdt': 10}
        rr = abs(payload['tp2'] - entry) / abs(entry - payload['stop'])
        self.assertLess(rr, 2.0)  # guard: this case really is float-below-2.0
        self.assertGreater(rr, 2.0 - 1e-9)  # ...but within epsilon of 2.0
        old = _mock_rules()
        try:
            result = main._build_order_preview(payload)
        finally:
            market_router.instrument_size_rules = old
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['reward_risk'], 2.0)

    def test_rr_clearly_below_2r_still_rejected(self):
        # RR 1.5 must still be rejected; epsilon only saves the boundary.
        entry = 1434.21
        payload = {'symbol': 'ETHUSDT', 'side': 'LONG', 'entry': entry,
                   'stop': entry * 0.99, 'tp1': entry * 1.01, 'tp2': entry * 1.015,
                   'equity_usdt': 10}
        old = _mock_rules()
        try:
            result = main._build_order_preview(payload)
        finally:
            market_router.instrument_size_rules = old
        self.assertFalse(result['ok'])
        self.assertIn('盈亏比', result['reason'])

if __name__ == '__main__':
    unittest.main()
