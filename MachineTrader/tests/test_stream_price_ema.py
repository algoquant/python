import csv
import os
import runpy
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo


class StreamPriceEmaTests(unittest.TestCase):
    def run_script(self, name, directory, sdk):
        script = Path(__file__).resolve().parents[1] / "scripts" / name
        config = Path(directory) / "config.env"
        config.write_text("DATA_FEED=sip\n", encoding="utf-8")
        with patch("sys.argv", [str(script), "SPY", "--config_file", str(config)]), \
                patch.dict(os.environ, {"DATA_DIR_NAME": directory + os.sep}), \
                patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                patch("signal.signal"), patch("builtins.print"):
            return runpy.run_path(str(script), run_name="__main__")

    def make_sdk(self):
        sdk = Mock()
        trade = SimpleNamespace(timestamp=datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc), price=100.0, size=100)
        client = sdk.create_data_client.return_value
        client.get_stock_latest_trade.return_value = {"SPY": trade}
        client.get_stock_latest_bar.return_value = {
            "SPY": Mock(model_dump=Mock(return_value={
                "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0, "volume": 100, "vwap": 100.0,
            }))
        }
        return sdk

    def test_streams_write_and_plot_price_ema(self):
        for name in ("stream_ticks_ema.py", "stream_ticks2bars.py"):
            with self.subTest(script=name), tempfile.TemporaryDirectory() as directory:
                namespace = self.run_script(name, directory, self.make_sdk())
                with patch("builtins.print"), patch("matplotlib.pyplot.savefig"):
                    if name == "stream_ticks_ema.py":
                        frame = namespace["calc_ema"](101.0, 100, "2026-12-23 10:00:01", namespace["price_frame"])
                    else:
                        timestamp = namespace["current_bar"]["bar_start_time"] + timedelta(seconds=1)
                        frame = namespace["calc_bar"](101.0, 100, timestamp, namespace["bar_frame"])
                    namespace["plot_ema"](frame, namespace["control_params"], namespace["file_names"])
                self.assertIn("price_ema", frame.columns)
                self.assertIn("upper_band", frame.columns)
                with open(namespace["data_file"], newline="", encoding="utf-8") as handle:
                    reader = csv.DictReader(handle)
                    self.assertIn("price_ema", reader.fieldnames)
                    self.assertEqual(len(list(reader)), 1)
                restarted = self.make_sdk()
                self.run_script(name, directory, restarted)
                restarted.create_data_stream_client.return_value.subscribe_trades.assert_called_once()

    def test_incompatible_existing_header_is_not_overwritten(self):
        for name in ("stream_ticks_ema.py", "stream_ticks2bars.py"):
            with self.subTest(script=name), tempfile.TemporaryDirectory() as directory:
                date = datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d")
                path = Path(directory) / f"prices_EMA_SPY_{date}.csv"
                if name == "stream_ticks_ema.py":
                    columns = ["timestamp", "symbol", "price", "trade_size", "ema_price", "volatility"]
                else:
                    columns = ["timestamp", "symbol", "open", "high", "low", "close", "vwap", "volume",
                               "ema_price", "volatility", "num_ticks"]
                original = ",".join(columns) + "\n"
                path.write_text(original, encoding="utf-8")
                sdk = self.make_sdk()
                with self.assertRaisesRegex(ValueError, "Incompatible CSV header"):
                    self.run_script(name, directory, sdk)
                self.assertEqual(path.read_text(encoding="utf-8"), original)
                sdk.create_data_stream_client.return_value.subscribe_trades.assert_not_called()


if __name__ == "__main__":
    unittest.main()
