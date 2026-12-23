import math
import unittest

from MachineTrader.helpers.calc_ema import EMACalculator


class WeightedZscoreTests(unittest.TestCase):
    def test_initialization_updates_missing_prices_and_reset(self):
        methods = (
            "calc_zscore_price_weighted",
            "calc_zscore_price_diff_weighted",
            "calc_zscore_price_diff_emm",
        )
        for name in methods:
            for alpha in (0.5, 1.0):
                with self.subTest(method=name, alpha=alpha):
                    calculator = EMACalculator()
                    calculate = getattr(calculator, name)
                    self.assertEqual(calculate(None, alpha, 10.0), (0.0, 0.0, 0.5))
                    self.assertEqual(calculate(100.0, alpha, 10.0), (0.0, 100.0, 0.5))

                    second = calculate(110.0, alpha, 10.0)
                    self.assertGreater(second[0], 0.0)
                    self.assertGreater(second[2], 0.0)
                    if name == "calc_zscore_price_weighted":
                        self.assertEqual(second, (1.0, 105.0, 10.0))
                        self.assertEqual(calculate(math.nan, alpha, 10.0), second)
                    else:
                        self.assertEqual(second, (20.0, 100.0, 0.5))
                        self.assertEqual(calculate(math.nan, alpha, 10.0), (0.0, 100.0, 0.5))
                        third = calculate(101.0, alpha, 10.0)
                        self.assertAlmostEqual(third[1], 105.0)
                        self.assertLess(third[0], 0.0)
                        if name == "calc_zscore_price_diff_emm":
                            self.assertAlmostEqual(third[0], -0.4)

                    calculator.reset()
                    self.assertEqual(calculate(None, alpha, 10.0), (0.0, 0.0, 0.5))
                    self.assertEqual(calculate(120.0, alpha, 10.0), (0.0, 120.0, 0.5))


if __name__ == "__main__":
    unittest.main()
