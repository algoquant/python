import argparse
import asyncio
import csv
import importlib
import json
import os
import runpy
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from zoneinfo import ZoneInfo

from alpaca.data.enums import DataFeed
import requests
import msgpack
import websockets

from MachineTrader.helpers.live_data import latest_alpaca_market_data_with_feed_fallback
from MachineTrader.helpers.market_data import MarketDataError, add_feed_argument, resolve_data_feed, resolve_iex_data_credentials
from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_common_driver_arg_parser,
    normalize_script_argv,
    parse_known_script_arguments,
    parse_script_arguments,
    parse_stream_bars_single_args,
)


def fake_submit_fanout(client):
    @asynccontextmanager
    async def open_fanout(url, *, env_file=None):
        previous_calls = client.submit_order.call_count
        async def messages():
            while client.submit_order.call_count == previous_calls:
                await asyncio.sleep(0.001)
            order = client.submit_order.call_args.kwargs["order_data"]
            yield json.dumps({
                "id": "order-1", "client_order_id": order.client_order_id,
                "symbol": order.symbol, "event": "fill", "status": "filled", "filled_qty": "1",
            })
        yield messages()
    return open_fanout


def use_real_script_blotter(sdk):
    from MachineTrader.helpers.alpacasdk import AlpacAPI

    blotter = AlpacAPI(enable_rate_limiting=False)
    sdk.configure_script_blotter.side_effect = blotter.configure_script_blotter
    sdk.record_script_trade_event.side_effect = blotter.record_script_trade_event


class SubmitConfirmationStreamTests(unittest.TestCase):
    def test_shared_submit_requires_client_order_id(self):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        from MachineTrader.helpers.confirmation_stream import submit_order_with_confirmations

        client = Mock()
        request = MarketOrderRequest(symbol="SPY", qty=1, side=OrderSide.BUY, time_in_force=TimeInForce.DAY)
        with self.assertRaisesRegex(ValueError, "client order ID"):
            asyncio.run(submit_order_with_confirmations(client, request, env_file=None, record_event=Mock()))
        client.submit_order.assert_not_called()

    def test_owner_waits_for_subscription_and_closes_clients_on_disconnect(self):
        from MachineTrader.helpers.confirmation_stream import ConfirmationStreamOwner

        async def run():
            owner = ConfirmationStreamOwner()
            stream = Mock()
            stream._dispatch = AsyncMock()
            close = stream.close = AsyncMock()
            owner._track_upstream(stream)
            async with websockets.serve(owner._handle_driver_client, "127.0.0.1", 0) as server:
                port = server.sockets[0].getsockname()[1]
                async with websockets.connect(f"ws://127.0.0.1:{port}") as client:
                    with self.assertRaises(asyncio.TimeoutError):
                        await asyncio.wait_for(client.recv(), 0.05)
                    await stream._dispatch({"stream": "listening", "data": {"streams": ["trade_updates"]}})
                    hello = json.loads(await asyncio.wait_for(client.recv(), 1))
                    self.assertTrue(hello["upstream_ready"])
                    await stream.close()
                    with self.assertRaises(websockets.exceptions.ConnectionClosed):
                        await client.recv()
                    self.assertFalse(owner._upstream_ready.is_set())
            close.assert_awaited_once()

        asyncio.run(run())

    def test_ready_fanout_starts_owner_if_unreachable_and_rejects_legacy_hello(self):
        from MachineTrader.helpers.confirmation_stream import open_ready_confirmation_fanout

        async def run():
            ready = True

            async def handler(client):
                payload = {"type": "hello", "channel": "trade_updates"}
                if ready:
                    payload["upstream_ready"] = True
                await client.send(json.dumps(payload))
                await client.wait_closed()

            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                original_connect = websockets.connect
                attempts = 0

                async def connect(*args, **kwargs):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        raise ConnectionRefusedError("not listening")
                    return await original_connect(*args, **kwargs)

                process = Mock(pid=42)
                process.poll.return_value = None
                with patch("MachineTrader.helpers.confirmation_stream.websockets.connect", side_effect=connect), \
                        patch("MachineTrader.helpers.confirmation_stream.spawn_confirmation_owner_process",
                              return_value=process) as spawn:
                    async with open_ready_confirmation_fanout(url, env_file="test.env"):
                        pass
                spawn.assert_called_once_with(env_file="test.env", listen_url=url)
                ready = False
                with self.assertRaisesRegex(RuntimeError, "restart"):
                    async with open_ready_confirmation_fanout(url):
                        pass

        asyncio.run(run())

    def test_owner_tracks_sdk_subscription_and_upstream_loss(self):
        from alpaca.trading.stream import TradingStream
        from MachineTrader.helpers.confirmation_stream import ConfirmationStreamOwner, open_ready_confirmation_fanout

        async def run():
            upstream_clients = []

            async def upstream(socket):
                upstream_clients.append(socket)
                await socket.recv()
                await socket.send(json.dumps({"stream": "authorization", "data": {"status": "authorized"}}))
                await socket.recv()
                await socket.send(json.dumps({"stream": "listening", "data": {"streams": ["trade_updates"]}}))
                await socket.wait_closed()

            async with websockets.serve(upstream, "127.0.0.1", 0) as upstream_server:
                url = f"ws://127.0.0.1:{upstream_server.sockets[0].getsockname()[1]}"
                stream = TradingStream("test-key", "test-secret", url_override=url)
                owner = ConfirmationStreamOwner()
                stream.subscribe_trade_updates(owner._handle_trade_update)
                owner._track_upstream(stream)
                task = asyncio.create_task(stream._run_forever())
                try:
                    async with websockets.serve(owner._handle_driver_client, "127.0.0.1", 0) as fanout:
                        fanout_url = f"ws://127.0.0.1:{fanout.sockets[0].getsockname()[1]}"
                        async with open_ready_confirmation_fanout(fanout_url) as client:
                            await upstream_clients[0].close()
                            with self.assertRaises(websockets.exceptions.ConnectionClosed):
                                await asyncio.wait_for(client.recv(), 2)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                    await stream.close()

        asyncio.run(run())

    def test_submit_captures_early_updates_and_reports_disconnect(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"

        async def run(disconnect):
            loop = asyncio.get_running_loop()
            connected = []

            async def handler(socket):
                connected.append(socket)
                await socket.send(json.dumps({
                    "type": "hello", "channel": "trade_updates", "upstream_ready": True,
                }))
                await socket.wait_closed()

            async with websockets.serve(handler, "127.0.0.1", 0) as server:
                with tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    config = root / "config.env"
                    url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
                    config.write_text(f"LOG_DIR={root}\nDATA_FEED=sip\nTRADE_PROXY_URL={url}\n")
                    sdk, client = Mock(), Mock()
                    use_real_script_blotter(sdk)
                    sdk.create_trade_clients.return_value = (client, Mock())
                    sdk.get_shares_to_trade.return_value = (1, 1)

                    async def send_updates(order):
                        socket = connected[0]
                        await socket.send(json.dumps({
                            "id": "other", "client_order_id": "other", "event": "fill", "status": "filled",
                        }))
                        for event, status in (("new", "new"), ("partial_fill", "partially_filled")):
                            await socket.send(json.dumps({
                                "id": "order-1", "client_order_id": order.client_order_id,
                                "event": event, "status": status,
                            }))
                        if disconnect:
                            await socket.close()
                        else:
                            await socket.send(json.dumps({
                                "id": "order-1", "client_order_id": order.client_order_id,
                                "event": "fill", "status": "filled",
                            }))

                    def submit(*, order_data):
                        asyncio.run_coroutine_threadsafe(send_updates(order_data), loop).result(timeout=3)
                        return Mock(id="order-1", model_dump=Mock(return_value={"id": "order-1", "symbol": "SPY"}))

                    client.submit_order.side_effect = submit
                    argv = [str(script), "SPY", "market", "buy", "1", "0", "--config_file", str(config)]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk):
                        if disconnect:
                            with self.assertRaisesRegex(SystemExit, "updates may have been missed"):
                                await asyncio.to_thread(runpy.run_path, str(script), run_name="__main__")
                        else:
                            await asyncio.to_thread(runpy.run_path, str(script), run_name="__main__")
                    client.submit_order.assert_called_once()
                    client.get_order_by_id.assert_not_called()
                    with next(root.glob("blotter_*.csv")).open(newline="") as handle:
                        rows = list(csv.DictReader(handle))
                    self.assertEqual(
                        [row["event"] for row in rows],
                        ["submission", "confirmation", "confirmation", "error" if disconnect else "confirmation"],
                    )
                    self.assertEqual([row["broker_event"] for row in rows[1:3]], ["new", "partial_fill"])
                    if not disconnect:
                        self.assertEqual(rows[-1]["broker_event"], "fill")

        for disconnect in (False, True):
            with self.subTest(disconnect=disconnect):
                asyncio.run(run(disconnect))

    def test_unavailable_fanout_prevents_submission(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nDATA_FEED=sip\n")
            client, sdk = Mock(), Mock()
            sdk.create_trade_clients.return_value = (client, Mock())
            sdk.get_shares_to_trade.return_value = (1, 1)

            @asynccontextmanager
            async def unavailable(*args, **kwargs):
                raise ConnectionError("owner unavailable")
                yield

            argv = [str(script), "SPY", "market", "buy", "1", "0", "--config_file", str(config)]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch("MachineTrader.helpers.confirmation_stream.open_ready_confirmation_fanout", unavailable), \
                    self.assertRaisesRegex(SystemExit, "owner unavailable"):
                runpy.run_path(str(script), run_name="__main__")
            client.submit_order.assert_not_called()


class MarketDataFeedTests(unittest.TestCase):
    def test_submit_scripts_use_explicit_price_without_quote_or_prompts(self):
        from alpaca.trading.enums import OrderSide, OrderType

        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nDATA_FEED=invalid\n")
            for name in ("submit_order.py", "submit_callback.py"):
                for side, price, extra in (
                    ("buy", 730.5, []),
                    ("sell", 730.5375, ["--order-type", "market", "--delta", "20"]),
                ):
                    with self.subTest(script=name, side=side):
                        sdk, client = Mock(), Mock()
                        sdk.create_trade_clients.return_value = (client, Mock())
                        sdk.get_position_and_available_shares.return_value = (None, 1, 0)
                        sdk.get_shares_to_trade.return_value = (1, 1)
                        client.submit_order.return_value = Mock(
                            id="order-1", model_dump=Mock(return_value={"id": "order-1", "symbol": "SPY"}),
                        )
                        sdk.submit_order.return_value = Mock(id="order-1")
                        client.get_order_by_id.return_value.status.value = "new"
                        argv = [str(scripts / name), "SPY", "--side", side, "--shares", "1",
                                "--price", str(price), "--config_file", str(config), *extra]
                        with patch("sys.argv", argv), \
                                patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                                patch("MachineTrader.helpers.confirmation_stream.open_ready_confirmation_fanout",
                                      fake_submit_fanout(client)), \
                                patch("builtins.input", side_effect=AssertionError("unexpected prompt")), \
                                patch("time.sleep"), patch("builtins.print"):
                            runpy.run_path(
                                str(scripts / name), run_name="__main__" if name == "submit_order.py" else None,
                            )
                        sdk.create_data_client.assert_not_called()
                        if name == "submit_order.py":
                            order = client.submit_order.call_args.kwargs["order_data"]
                            self.assertEqual(order.type, OrderType.LIMIT)
                            self.assertEqual(order.side, OrderSide(side))
                            self.assertEqual(float(order.limit_price), price)
                            client.get_order_by_id.assert_not_called()
                        else:
                            sdk.submit_order.assert_called_once_with("SPY", 1, OrderSide(side), "limit", price)

    def test_submit_scripts_reject_invalid_explicit_price_before_clients(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        for name in ("submit_order.py", "submit_callback.py"):
            for price in ("0", "-1", "nan", "inf", "invalid"):
                with self.subTest(script=name, price=price):
                    argv = [str(scripts / name), "SPY", "--side", "buy", "--shares", "1", "--price", price]
                    with patch("sys.argv", argv), patch("sys.stderr"), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI") as sdk, \
                            self.assertRaises(SystemExit):
                        runpy.run_path(str(scripts / name), run_name="__main__")
                    sdk.assert_not_called()

    def test_submit_callback_passes_explicit_price_to_broker_request(self):
        from alpaca.trading.enums import OrderSide, OrderType
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_callback.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\n")
            sdk = AlpacAPI(enable_rate_limiting=False)
            client = Mock()
            sdk.trading_client = client
            sdk.create_trade_clients = Mock(return_value=(client, Mock()))
            sdk.create_data_client = Mock()
            sdk.get_position_and_available_shares = Mock(return_value=(None, 1, 0))
            sdk.get_shares_to_trade = Mock(return_value=(1, 1))
            response = Mock(id="order-1", symbol="SPY", type="limit", side=OrderSide.BUY, qty="1")
            response.model_dump.return_value = {"id": "order-1", "symbol": "SPY", "limit_price": "730.5"}
            client.submit_order.return_value = response
            client.get_order_by_id.return_value.status.value = "new"
            client.get_order_by_id.return_value.model_dump.return_value = {"id": "order-1", "status": "new"}
            argv = [str(script), "SPY", "--side", "buy", "--shares", "1",
                    "--price", "730.5", "--config_file", str(config)]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch.object(sdk, "_is_market_open_now", return_value=False), \
                    patch("builtins.input", side_effect=AssertionError("unexpected prompt")), patch("time.sleep"):
                runpy.run_path(str(script))
            order = client.submit_order.call_args.kwargs["order_data"]
            self.assertEqual(order.type, OrderType.LIMIT)
            self.assertEqual(float(order.limit_price), 730.5)
            sdk.create_data_client.assert_not_called()
            with Path(sdk.script_blotter_path()).open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0]["limit_price"], "730.5")

    def test_submit_argument_options_override_positionals(self):
        from MachineTrader.helpers.parse_args import add_submit_order_arguments, resolve_submit_order_inputs

        for adjustment_name in ("delta", "price_adjustment"):
            with self.subTest(adjustment_name=adjustment_name):
                parser = argparse.ArgumentParser()
                add_submit_order_arguments(parser, adjustment_name=adjustment_name)
                args = parser.parse_args([
                    "SPY", "market", "buy", "2", "0.1", "--order-type", "limit",
                    "--side", "sell", "--shares", "4", "--delta", "0.5",
                ])
                self.assertEqual(
                    resolve_submit_order_inputs(args, adjustment_name=adjustment_name),
                    ("SPY", "limit", "sell", 4, 0.5),
                )

    def test_order_quote_rejects_invalid_side_without_requesting_data(self):
        from MachineTrader.helpers.market_data import fetch_order_reference_quote

        client = Mock()
        with self.assertRaisesRegex(ValueError, "Side must be"):
            fetch_order_reference_quote(client, "SPY", DataFeed.IEX, "invalid")
        client.get_stock_latest_quote.assert_not_called()

    def test_shared_script_argument_parsers(self):
        parser = argparse.ArgumentParser()
        parser.add_argument("--config_file")
        parser.add_argument("symbol", nargs="?")
        with patch("sys.argv", ["script.py", "SPY", "--config_file", "custom.env"]):
            argv = normalize_script_argv()
        args = parse_script_arguments(parser, argv)
        self.assertEqual((args.symbol, args.config_file), ("SPY", "custom.env"))
        known, unknown = parse_known_script_arguments(
            parser, ["--config_file", "custom.env", "--extra"]
        )
        self.assertEqual(known.config_file, "custom.env")
        self.assertEqual(unknown, ["--extra"])

    def test_canonical_directory_fields_and_legacy_aliases(self):
        from MachineTrader.helpers.parse_args import resolve_config_value, resolve_log_dir, resolve_source_dir

        self.assertEqual(resolve_config_value(
            {"CONFIG_FILE": "new.env", "ENV_FILE_NAME": "old.env"},
            "CONFIG_FILE", "ENV_FILE_NAME",
        ), "new.env")
        self.assertEqual(resolve_config_value(
            {"ENV_FILE_NAME": "old.env"},
            "CONFIG_FILE", "ENV_FILE_NAME",
        ), "old.env")
        self.assertEqual(resolve_source_dir(
            {"SOURCE_DIR": "/new/source", "SOURCE_DIR_NAME": "/old/source"},
        ), "/new/source")
        self.assertEqual(resolve_source_dir(
            {"SOURCE_DIR_NAME": "/old/source"},
        ), "/old/source")
        self.assertEqual(resolve_log_dir(
            {"LOG_DIR": "/new/logs", "LOG_DIR_NAME": "/old/logs"},
        ), "/new/logs")
        self.assertEqual(resolve_log_dir(
            {"LOG_DIR_NAME": "/old/logs"},
        ), "/old/logs")
    def test_config_file_argument_and_legacy_alias(self):
        parser = argparse.ArgumentParser()
        add_config_file_argument(parser, default="default.env")
        self.assertEqual(parser.parse_args([]).env_file, "default.env")
        for option in ("--config_file", "--env-file", "--env_file"):
            with self.subTest(option=option):
                self.assertEqual(parser.parse_args([option, "custom.env"]).env_file, "custom.env")
                self.assertEqual(
                    parse_stream_bars_single_args(["SPY", option, "custom.env"]).env_file,
                    "custom.env",
                )
        for option in ("--symbol-file-name", "--symbol_file_name", "--SYMBOL_FILE_NAME"):
            self.assertEqual(parser.parse_args([option, "symbols.csv"]).symbol_file_name, "symbols.csv")

    def test_driver_parsers_accept_config_file_and_legacy_alias(self):
        for symbol_file_option in (False, True):
            parser = create_common_driver_arg_parser(
                description="test", symbols_help="", limit_spread_help="",
                eod_flatten_help="", message_file_help="", config_file_option=symbol_file_option,
            )
            for option in ("--config_file", "--env-file", "--env_file"):
                with self.subTest(symbol_file_option=symbol_file_option, option=option):
                    self.assertEqual(parser.parse_args([option, "driver.env"]).env_file, "driver.env")

    def test_confirmation_owner_command_passes_config_file_to_owner(self):
        from MachineTrader import confirm_stream_owner
        from MachineTrader.helpers.confirmation_stream import build_confirmation_owner_command

        command = build_confirmation_owner_command(env_file="custom.env", listen_url="ws://localhost:8766")
        self.assertEqual(command[3:], ["--config_file", "custom.env", "--listen-url", "ws://localhost:8766"])
        owner = Mock()
        owner.run = AsyncMock()
        owner.close = AsyncMock()
        with patch("sys.argv", ["confirm_stream_owner", *command[3:]]), \
                patch.object(confirm_stream_owner, "ConfirmationStreamOwner", return_value=owner) as factory:
            asyncio.run(confirm_stream_owner._main_async())
        factory.assert_called_once_with(env_file="custom.env", listen_url="ws://localhost:8766")
        owner.run.assert_awaited_once()
        owner.close.assert_awaited_once()

    def test_legacy_and_master_parsers_accept_config_file(self):
        from MachineTrader.helpers.args import GetArgs
        from MachineTrader.helpers import master_driver_core

        for option in ("--config_file", "--env-file", "--env_file"):
            with self.subTest(option=option), patch("sys.argv", ["driver", option, "custom.env"]):
                self.assertEqual(GetArgs().parse_arguments().env_file, "custom.env")
                self.assertEqual(master_driver_core._parse_args().env_file, "custom.env")
        with patch("sys.argv", ["driver"]):
            self.assertIsNone(GetArgs().parse_arguments().env_file)

    def test_strategy_entrypoints_forward_config_file(self):
        cases = {
            "master_driver": "_resolve_symbols_from_args",
            "master_momentum": "_resolve_symbols_and_quantity_map_from_args",
            "master_backtest": "_resolve_symbols_and_quantity_map_from_args",
            "master_pairs": "_resolve_pair_config",
        }
        for name, resolver in cases.items():
            with self.subTest(driver=name):
                module = importlib.import_module(f"MachineTrader.strategies.{name}")
                with patch("sys.argv", [name, "--config_file", "custom.env"]), \
                        patch.object(module, resolver, side_effect=RuntimeError("stop before trading")) as resolve, \
                        self.assertRaisesRegex(RuntimeError, "stop before trading"):
                    asyncio.run(module._main_async())
                argument = resolve.call_args.args[0]
                self.assertEqual(argument if name == "master_pairs" else argument.env_file, "custom.env")

    def test_precedence_and_invalid_values(self):
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "config.env"
            env_file.write_text("DATA_FEED=SIP\n")
            self.assertEqual(resolve_data_feed(None, env_file), DataFeed.SIP)
            self.assertEqual(resolve_data_feed("iex", env_file), DataFeed.IEX)
            env_file.write_text("DATA_FEED=invalid\n")
            self.assertEqual(resolve_data_feed("sip", env_file), DataFeed.SIP)
            with self.assertRaisesRegex(ValueError, "DATA_FEED"):
                resolve_data_feed(None, env_file)
            env_file.write_text("OTHER=value\n")
            self.assertEqual(resolve_data_feed(None, env_file), DataFeed.IEX)
            self.assertEqual(resolve_data_feed(None, Path(directory) / "missing"), DataFeed.IEX)

    def test_feed_argument_defaults_to_none_and_rejects_unknown(self):
        parser = argparse.ArgumentParser()
        add_feed_argument(parser)
        self.assertIsNone(parser.parse_args([]).feed)
        self.assertEqual(parser.parse_args(["--feed", "SIP"]).feed, "sip")
        with self.assertRaises(SystemExit):
            parser.parse_args(["--feed", "invalid"])

    def test_iex_credentials_come_only_from_selected_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                "ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
                "ALPACA_DATA_KEY=data-key\nALPACA_DATA_SECRET=data-secret\n"
            )
            with patch.dict("os.environ", {
                "ALPACA_TRADE_KEY": "inherited-key", "ALPACA_TRADE_SECRET": "inherited-secret",
                "DATA_KEY": "other-key", "DATA_SECRET": "other-secret",
            }):
                self.assertEqual(resolve_iex_data_credentials(DataFeed.IEX, config), ("file-key", "file-secret"))
                self.assertIsNone(resolve_iex_data_credentials(DataFeed.SIP, config))

            for content in ("", "ALPACA_TRADE_KEY=file-key\n", "ALPACA_TRADE_SECRET=file-secret\n"):
                config.write_text(content)
                with self.subTest(content=content), self.assertRaisesRegex(ValueError, "ALPACA_TRADE_KEY.*ALPACA_TRADE_SECRET"):
                    resolve_iex_data_credentials(DataFeed.IEX, config)
            with self.assertRaisesRegex(ValueError, "not found"):
                resolve_iex_data_credentials(DataFeed.IEX, Path(directory) / "missing")

    def test_sdk_clients_use_explicit_credentials_instead_of_environment(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("DATA_KEY=config-data\nDATA_SECRET=config-secret\n")
            with patch.dict("os.environ", {"DATA_KEY": "stale-key", "DATA_SECRET": "stale-secret"}), \
                    patch("MachineTrader.helpers.alpacasdk.StockHistoricalDataClient") as historical, \
                    patch("MachineTrader.helpers.alpacasdk.StockDataStream") as stream:
                sdk = AlpacAPI(enable_rate_limiting=False)
                sdk.create_data_client(env_file=str(config), credentials=("trade-key", "trade-secret"))
                sdk.create_data_stream_client(env_file=str(config), feed=DataFeed.IEX, credentials=("trade-key", "trade-secret"))
                historical.assert_called_once_with("trade-key", "trade-secret")
                stream.assert_called_once_with("trade-key", "trade-secret", feed=DataFeed.IEX)

    def test_error_message_includes_http_status(self):
        from MachineTrader.helpers.market_data import stop_on_market_data_error

        response = requests.Response()
        response.status_code = 401
        error = requests.HTTPError("Unauthorized", response=response)
        with self.assertRaisesRegex(SystemExit, "Alpaca market data error.*HTTP 401.*Unauthorized"):
            with stop_on_market_data_error("latest quote for SPY"):
                raise error

    def test_stream_stops_on_authentication_and_server_errors(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI
        from MachineTrader.helpers.market_data import FailFastStockDataStream

        sdk = AlpacAPI(enable_rate_limiting=False)
        with patch("MachineTrader.helpers.alpacasdk.load_dotenv"):
            stream = sdk.create_data_stream_client(
                feed=DataFeed.IEX, credentials=("key", "secret"), stop_on_error=True
            )
        self.assertIsInstance(stream, FailFastStockDataStream)

        async def handler(_event):
            pass

        stream.subscribe_trades(handler, "SPY")
        with patch.object(stream, "_start_ws", new=AsyncMock(side_effect=ValueError("unauthorized"))) as start, \
                patch.object(stream, "close", new=AsyncMock()) as close:
            with self.assertRaisesRegex(ValueError, "unauthorized"):
                asyncio.run(stream._run_forever())
        self.assertEqual(start.await_count, 1)
        close.assert_awaited_once()
        with self.assertRaisesRegex(MarketDataError, "subscription rejected"):
            asyncio.run(stream._dispatch({"T": "error", "msg": "subscription rejected", "code": 402}))
        with self.assertRaisesRegex(ValueError, "invalid timestamp"):
            asyncio.run(stream._dispatch({"T": "t", "S": "SPY", "p": 100}))

        from MachineTrader.helpers.market_data import validate_bar_event
        validate_bar_event({
            "S": "SPY", "c": 100,
            "t": msgpack.Timestamp.from_datetime(datetime.now(timezone.utc)),
        })

    def test_fail_fast_stream_honors_stop_while_awaiting_subscription(self):
        from MachineTrader.helpers.market_data import FailFastStockDataStream

        async def exercise():
            stream = FailFastStockDataStream("key", "secret")
            with patch.object(stream, "_start_ws", new=AsyncMock()) as start, \
                    patch.object(stream, "close", new=AsyncMock()) as close:
                task = asyncio.create_task(stream._run_forever())
                await asyncio.sleep(0)
                stream.stop()
                await asyncio.wait_for(task, timeout=1)
            start.assert_not_awaited()
            close.assert_awaited_once()
            self.assertIsNone(stream._run)

        asyncio.run(exercise())

    def test_fail_fast_stream_closes_and_does_not_retry_after_receive_failure(self):
        from MachineTrader.helpers.market_data import FailFastStockDataStream

        stream = FailFastStockDataStream("key", "secret")

        async def handler(_event):
            pass

        stream.subscribe_trades(handler, "SPY")
        with patch.object(stream, "_start_ws", new=AsyncMock()) as start, \
                patch.object(stream, "_send_subscribe_msg", new=AsyncMock()), \
                patch.object(stream, "_consume", new=AsyncMock(side_effect=OSError("connection lost"))) as consume, \
                patch.object(stream, "close", new=AsyncMock()) as close:
            with self.assertRaisesRegex(OSError, "connection lost"):
                asyncio.run(stream._run_forever())
        start.assert_awaited_once()
        consume.assert_awaited_once()
        close.assert_awaited_once()
        self.assertIsNone(stream._run)

    def test_fail_fast_stream_closes_after_active_stop(self):
        from MachineTrader.helpers.market_data import FailFastStockDataStream

        stream = FailFastStockDataStream("key", "secret")

        async def handler(_event):
            pass

        async def consume(_run):
            stream.stop()
            return False

        stream.subscribe_trades(handler, "SPY")
        with patch.object(stream, "_start_ws", new=AsyncMock()), \
                patch.object(stream, "_send_subscribe_msg", new=AsyncMock()), \
                patch.object(stream, "_consume", new=AsyncMock(side_effect=consume)), \
                patch.object(stream, "close", new=AsyncMock()) as close:
            asyncio.run(stream._run_forever())
        close.assert_awaited_once()
        self.assertIsNone(stream._run)

    def test_strategy_proxy_stream_stops_on_malformed_bar(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        techindic = types.ModuleType("TechIndic")
        techindic.Bar = Mock()
        strategy = Mock()
        strategy.alpaca_sdk.data_proxy_url = "ws://localhost:8765"
        strategy.execute_strategy = AsyncMock()
        socket = MagicMock()
        socket.__aiter__.return_value = ['[{"T":"b","S":"SPY","c":100}]']
        connection = MagicMock()
        connection.__aenter__ = AsyncMock(return_value=socket)
        connection.__aexit__ = AsyncMock(return_value=False)
        with patch.dict("sys.modules", {"TechIndic": techindic}), \
                patch("websockets.connect", return_value=connection) as connect:
            with self.assertRaisesRegex(MarketDataError, "invalid timestamp"):
                asyncio.run(AlpacAPI.stream_bars("SPY", strategy, stop_on_error=True))
        connect.assert_called_once_with("ws://localhost:8765")
        strategy.execute_strategy.assert_not_awaited()

    def test_proxy_consumer_stops_on_connection_failure(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "stream_bars_single_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"DATA_DIR_NAME={directory}/\n")
            techindic = types.ModuleType("TechIndic")
            techindic.Bar = Mock()
            connection = MagicMock()
            connection.__aenter__ = AsyncMock(side_effect=OSError("proxy offline"))
            with patch.dict("sys.modules", {"TechIndic": techindic}), \
                    patch("sys.argv", [str(script), "SPY", "--nofile", "--config_file", str(config)]):
                stream = runpy.run_path(str(script))["stream_bars"]
            with patch("websockets.connect", return_value=connection) as connect:
                with self.assertRaisesRegex(MarketDataError, "proxy offline"):
                    asyncio.run(stream())
            connect.assert_called_once()

    def test_submit_order_stops_on_bad_or_missing_quote_without_submitting(self):
        from alpaca.common.exceptions import APIError

        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            for value in (APIError('{"code":401,"message":"unauthorized"}'), {},
                          {"SPY": Mock(ask_price=float("nan"), bid_price=100)}):
                with self.subTest(value=type(value).__name__):
                    client = Mock()
                    if isinstance(value, Exception):
                        client.get_stock_latest_quote.side_effect = value
                    else:
                        client.get_stock_latest_quote.return_value = value
                    trading_client = Mock()
                    sdk = Mock()
                    sdk.create_trade_clients.return_value = (trading_client, Mock())
                    sdk.create_data_client.return_value = client
                    sdk.get_shares_to_trade.return_value = (0, 1)
                    argv = [str(script), "SPY", "limit", "buy", "1", "0.5", "--config_file", str(config)]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            self.assertRaisesRegex(SystemExit, "Alpaca market data error.*latest quote"):
                        runpy.run_path(str(script), run_name="__main__")
                    trading_client.submit_order.assert_not_called()

    def test_limit_order_validates_only_its_reference_price(self):
        from alpaca.trading.enums import OrderSide

        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            cases = [
                ("sell", types.SimpleNamespace(ask_price=0, bid_price=100), 100.5),
                ("sell", types.SimpleNamespace(bid_price=100), 100.5),
                ("buy", types.SimpleNamespace(ask_price=100, bid_price=0), 99.5),
                ("buy", types.SimpleNamespace(ask_price=100), 99.5),
            ]
            for side, quote, expected_limit in cases:
                with self.subTest(side=side, quote=quote):
                    trading_client = Mock()
                    trading_client.submit_order.return_value = Mock(
                        id="order-1", model_dump=Mock(return_value={"id": "order-1", "symbol": "SPY"}),
                    )
                    sdk = Mock()
                    sdk.create_trade_clients.return_value = (trading_client, Mock())
                    sdk.get_shares_to_trade.return_value = (0, 1)
                    sdk.create_data_client.return_value.get_stock_latest_quote.return_value = {"SPY": quote}
                    argv = [str(script), "SPY", "limit", side, "1", "0.5", "--config_file", str(config)]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            patch("MachineTrader.helpers.confirmation_stream.open_ready_confirmation_fanout",
                                  fake_submit_fanout(trading_client)), patch("builtins.print"):
                        runpy.run_path(str(script), run_name="__main__")
                    order = trading_client.submit_order.call_args.kwargs["order_data"]
                    self.assertEqual(order.side, OrderSide(side))
                    self.assertEqual(float(order.limit_price), expected_limit)

            for side, quote, field in (
                ("sell", types.SimpleNamespace(ask_price=100, bid_price=0), "bid"),
                ("buy", types.SimpleNamespace(ask_price=0, bid_price=100), "ask"),
            ):
                with self.subTest(side=side, invalid_field=field):
                    trading_client = Mock()
                    sdk = Mock()
                    sdk.create_trade_clients.return_value = (trading_client, Mock())
                    sdk.get_shares_to_trade.return_value = (0, 1)
                    sdk.create_data_client.return_value.get_stock_latest_quote.return_value = {"SPY": quote}
                    argv = [str(script), "SPY", "limit", side, "1", "0.5", "--config_file", str(config)]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            self.assertRaisesRegex(SystemExit, f"Invalid {field} price for SPY"):
                        runpy.run_path(str(script), run_name="__main__")
                    trading_client.submit_order.assert_not_called()

    def test_selected_feed_never_falls_back_to_another_feed(self):
        client = Mock()
        client.get_stock_latest_bar.side_effect = RuntimeError("unavailable")
        with self.assertRaisesRegex(RuntimeError, "SIP market data request failed"):
            latest_alpaca_market_data_with_feed_fallback(
                data_client=client, symbols=["SPY"], selected_feed=DataFeed.SIP
            )
        self.assertEqual(client.get_stock_latest_bar.call_count, 1)
        self.assertEqual(client.get_stock_latest_bar.call_args.args[0].feed, DataFeed.SIP)

    def test_existing_unselected_helper_still_falls_back(self):
        client = Mock()
        client.get_stock_latest_bar.side_effect = [RuntimeError("unavailable"), {"SPY": object()}]
        client.get_stock_latest_quote.return_value = {"SPY": object()}
        feed, _, _, _ = latest_alpaca_market_data_with_feed_fallback(
            data_client=client, symbols=["SPY"], print_fn=Mock()
        )
        self.assertEqual(feed, DataFeed.IEX)
        self.assertEqual(
            [call.args[0].feed for call in client.get_stock_latest_bar.call_args_list],
            [DataFeed.SIP, DataFeed.IEX],
        )

    def test_submit_order_uses_resolved_feed_for_quote(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "config.env"
            env_file.write_text(f"LOG_DIR={directory}\nDATA_FEED=sip\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            for cli_feed, expected in (([], DataFeed.SIP), (["--feed", "iex"], DataFeed.IEX)):
                with self.subTest(feed=expected):
                    data_client = Mock()
                    data_client.get_stock_latest_quote.side_effect = RuntimeError("stop before order")
                    sdk = Mock()
                    sdk.create_trade_clients.return_value = (Mock(), Mock())
                    sdk.create_data_client.return_value = data_client
                    sdk.get_shares_to_trade.return_value = (0, 1)
                    argv = [str(script), "SPY", "limit", "buy", "1", "0.5",
                            "--config_file", str(env_file), *cli_feed]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            self.assertRaisesRegex(SystemExit, "Alpaca market data error.*stop before order"):
                        runpy.run_path(str(script), run_name="__main__")
                    quote_request = data_client.get_stock_latest_quote.call_args.args[0]
                    self.assertEqual(quote_request.feed, expected)
                    sdk.create_trade_clients.assert_called_once_with(env_file=str(env_file))
                    sdk.create_data_client.assert_called_once_with(
                        env_file=str(env_file),
                        credentials=("file-key", "file-secret") if expected == DataFeed.IEX else None,
                    )

    def test_submit_callback_preserves_limit_quote_validation(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_callback.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nDATA_FEED=sip\n")
            for side, quote, expected in (
                ("buy", types.SimpleNamespace(ask_price=100, bid_price=99), 99.5),
                ("sell", types.SimpleNamespace(ask_price=100, bid_price=99), 99.5),
                ("sell", types.SimpleNamespace(ask_price=0, bid_price=99), None),
            ):
                with self.subTest(side=side, quote=quote):
                    sdk, client = Mock(), Mock()
                    sdk.create_trade_clients.return_value = (client, Mock())
                    sdk.get_position_and_available_shares.return_value = (None, 1, 0)
                    sdk.get_shares_to_trade.return_value = (1, 1)
                    sdk.create_data_client.return_value.get_stock_latest_quote.return_value = {"SPY": quote}
                    sdk.submit_order.return_value = Mock(id="order-1")
                    client.get_order_by_id.return_value.status.value = "new"
                    argv = [str(script), "SPY", "limit", side, "1", "0.5", "--config_file", str(config)]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            patch("time.sleep"), patch("builtins.print"):
                        if expected is None:
                            with self.assertRaisesRegex(SystemExit, "Invalid ask price"):
                                runpy.run_path(str(script))
                            sdk.submit_order.assert_not_called()
                        else:
                            runpy.run_path(str(script))
                            self.assertEqual(sdk.submit_order.call_args.args[-1], expected)
                            request = sdk.create_data_client.return_value.get_stock_latest_quote.call_args.args[0]
                            self.assertEqual(request.feed, DataFeed.SIP)

    def test_streaming_uses_cli_feed_and_selected_env_file(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "config.env"
            env_file.write_text("DATA_FEED=sip\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            for name in ("stream_bars_single.py", "stream_bars_multi.py", "stream_prices_single.py",
                         "stream_ticks2bars.py", "stream_ticks_ema.py"):
                with self.subTest(script=name):
                    sdk = Mock()
                    sdk.create_data_stream_client.side_effect = RuntimeError("stop before streaming")
                    argv = [str(scripts / name), "SPY", "--config_file", str(env_file), "--feed", "iex"]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            self.assertRaisesRegex(RuntimeError, "stop before streaming"):
                        runpy.run_path(str(scripts / name), run_name="__main__")
                    sdk.create_data_stream_client.assert_called_once_with(
                        env_file=str(env_file), feed=DataFeed.IEX, credentials=("file-key", "file-secret"), stop_on_error=True
                    )
                    if name in ("stream_ticks2bars.py", "stream_ticks_ema.py"):
                        sdk.create_data_client.assert_called_once_with(
                            env_file=str(env_file), credentials=("file-key", "file-secret")
                        )

    def test_proxy_resolves_cli_feed_against_selected_env_file(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "live_data_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "config.env"
            env_file.write_text("DATA_FEED=sip\nSTRATEGY_SYMBOLS=SPY\n")
            argv = [str(script), "--config_file", str(env_file), "--feed", "iex"]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.market_data.resolve_data_feed",
                          side_effect=RuntimeError("stop before proxy starts")) as resolve, \
                    self.assertRaisesRegex(RuntimeError, "stop before proxy starts"):
                runpy.run_path(str(script), run_name="__main__")
            resolve.assert_called_once_with("iex", str(env_file))

    def test_proxy_authentication_uses_file_trade_keys_without_fallback(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "live_data_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"DATA_DIR_NAME={directory}\nSTRATEGY_SYMBOLS=SPY\n"
                "ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
                "ALPACA_DATA_KEY=data-key\nALPACA_DATA_SECRET=data-secret\n"
            )
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch.dict("os.environ", {"ALPACA_TRADE_KEY": "stale", "ALPACA_TRADE_SECRET": "stale"}):
                namespace = runpy.run_path(str(script))
            relay = namespace["relay_alpaca_stream"]
            socket = Mock()
            socket.recv = AsyncMock(side_effect=['[{"T":"success"}]', '[{"T":"error","msg":"rejected"}]'])
            socket.send = AsyncMock()
            connection = MagicMock()
            connection.__aenter__ = AsyncMock(return_value=socket)
            connection.__aexit__ = AsyncMock(return_value=False)
            fallback = Mock()
            with patch.dict(relay.__globals__, {
                "proxy_schedule_status": Mock(return_value=(True, "")),
                "fetch_supabase_data_keys": fallback,
                "_log_proxy_error": Mock(),
            }), patch.object(namespace["websockets"], "connect", new=AsyncMock(return_value=connection)):
                with self.assertRaisesRegex(MarketDataError, "authentication rejected"):
                    asyncio.run(relay())
            auth_message = json.loads(socket.send.await_args.args[0])
            self.assertEqual((auth_message["key"], auth_message["secret"]), ("file-key", "file-secret"))
            fallback.assert_not_called()

    def test_proxy_main_stops_server_when_relay_fails(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "live_data_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"DATA_DIR_NAME={directory}\nSTRATEGY_SYMBOLS=SPY\n"
                "ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
            )
            with patch("sys.argv", [str(script), "--config_file", str(config)]):
                namespace = runpy.run_path(str(script))
            main = namespace["main"]

            async def exercise():
                closed = asyncio.Event()
                server = Mock()
                server.wait_closed = AsyncMock(side_effect=closed.wait)
                server.close = Mock(side_effect=closed.set)
                async def heartbeat():
                    await asyncio.Event().wait()
                async def relay():
                    raise MarketDataError("Alpaca market data error (proxy): rejected")
                with patch.dict(main.__globals__, {
                    "acquire_proxy_lock": Mock(),
                    "proxy_heartbeat_loop": heartbeat,
                    "relay_alpaca_stream": relay,
                }), patch.object(namespace["websockets"], "serve", new=AsyncMock(return_value=server)):
                    with self.assertRaisesRegex(MarketDataError, "rejected"):
                        await main()
                server.close.assert_called_once()

            asyncio.run(exercise())

    def test_proxy_restarts_after_disconnect_and_retries_failed_reconnection(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "live_data_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"DATA_DIR_NAME={directory}\nSTRATEGY_SYMBOLS=SPY\n"
                "ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
            )
            with patch("sys.argv", [str(script), "--config_file", str(config)]):
                namespace = runpy.run_path(str(script))
            main = namespace["main"]
            state = main.__globals__

            def connection_with_messages(messages):
                socket = Mock()
                socket.recv = AsyncMock(side_effect=messages)
                socket.send = AsyncMock()
                connection = MagicMock()
                connection.__aenter__ = AsyncMock(return_value=socket)
                connection.__aexit__ = AsyncMock(return_value=False)
                return connection, socket

            banner = '[{"T":"success","msg":"connected"}]'
            auth = '[{"T":"success","msg":"authenticated"}]'
            subscription = '[{"T":"subscription","bars":["SPY"]}]'
            first, _ = connection_with_messages([
                banner, auth, subscription, websockets.ConnectionClosedError(None, None),
            ])
            second, recovered_socket = connection_with_messages([
                banner, auth, subscription,
                '{"T":"b","S":"SPY","t":"2026-12-22T20:00:00Z","c":100.0}',
                asyncio.CancelledError(),
            ])

            async def exercise():
                servers = []

                async def serve(*args, **kwargs):
                    closed = asyncio.Event()
                    server = Mock()
                    server.wait_closed = AsyncMock(side_effect=closed.wait)
                    server.close = Mock(side_effect=closed.set)
                    servers.append(server)
                    return server

                async def heartbeat():
                    await asyncio.Event().wait()

                reload_result = types.SimpleNamespace(
                    env_values=state["env_values"], env_file_signature=None,
                    symbols=["SPY"], schedule=(state["PROXY_START_TIME"], state["PROXY_END_TIME"]),
                    symbols_changed=False,
                )
                clear = Mock(wraps=state["_clear_stale_market_data"])
                with patch.dict(state, {
                    "acquire_proxy_lock": Mock(),
                    "proxy_heartbeat_loop": heartbeat,
                    "proxy_schedule_status": Mock(return_value=(True, "active")),
                    "reload_proxy_configuration": Mock(return_value=reload_result),
                    "_append_completed_bars_to_csv": Mock(),
                    "_log_proxy_error": Mock(),
                    "_clear_stale_market_data": clear,
                }), patch.object(namespace["websockets"], "serve", side_effect=serve), \
                        patch.object(namespace["websockets"], "connect", new=AsyncMock(
                            side_effect=[first, OSError("offline"), second],
                        )) as connect, \
                        patch.object(namespace["websockets"], "broadcast") as broadcast, \
                        patch.object(namespace["asyncio"], "sleep", new_callable=AsyncMock) as sleep, \
                        patch("builtins.print"):
                    with self.assertRaises(asyncio.CancelledError):
                        await main()
                self.assertEqual(connect.await_count, 3)
                self.assertEqual(sleep.await_args_list, [unittest.mock.call(60)] * 2)
                self.assertEqual(clear.call_count, 2)
                self.assertEqual(len(servers), 3)
                for server in servers:
                    server.close.assert_called_once()
                self.assertEqual(recovered_socket.send.await_count, 2)
                self.assertEqual(json.loads(broadcast.call_args.args[1])[0]["c"], 100.0)

            asyncio.run(exercise())

    def test_proxy_does_not_retry_authentication_failure_after_disconnect(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "live_data_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"DATA_DIR_NAME={directory}\nSTRATEGY_SYMBOLS=SPY\n"
                "ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
            )
            with patch("sys.argv", [str(script), "--config_file", str(config)]):
                namespace = runpy.run_path(str(script))
            main = namespace["main"]
            runner = AsyncMock(side_effect=[
                namespace["ProxyStreamDisconnected"]("closed"),
                MarketDataError("authentication rejected"),
            ])
            with patch.dict(main.__globals__, {
                "acquire_proxy_lock": Mock(),
                "_run_proxy_server": runner,
                "_clear_stale_market_data": Mock(),
            }), patch.object(namespace["asyncio"], "sleep", new_callable=AsyncMock) as sleep, \
                    patch("builtins.print"):
                with self.assertRaisesRegex(MarketDataError, "authentication rejected"):
                    asyncio.run(main())
            self.assertEqual(runner.await_count, 2)
            sleep.assert_awaited_once_with(60)

    def test_proxy_initial_connection_failure_remains_fatal(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "live_data_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"DATA_DIR_NAME={directory}\nSTRATEGY_SYMBOLS=SPY\n"
                "ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
            )
            with patch("sys.argv", [str(script), "--config_file", str(config)]):
                namespace = runpy.run_path(str(script))
            main = namespace["main"]
            runner = AsyncMock(side_effect=namespace["ProxyConnectionFailure"]("offline"))
            with patch.dict(main.__globals__, {
                "acquire_proxy_lock": Mock(), "_run_proxy_server": runner,
            }), patch.object(namespace["asyncio"], "sleep", new_callable=AsyncMock) as sleep:
                with self.assertRaisesRegex(MarketDataError, "offline"):
                    asyncio.run(main())
            runner.assert_awaited_once()
            sleep.assert_not_awaited()

    def test_live_prices_uses_config_file_for_credentials_and_feed(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_prices.py"
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.env"
            config_file.write_text("DATA_FEED=sip\n")
            data_client = Mock()
            data_client.get_stock_latest_quote.side_effect = RuntimeError("stop before request")
            sdk = Mock()
            sdk.create_data_client.return_value = data_client
            argv = [str(script), "SPY", "--config_file", str(config_file)]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.auth.AccountAuth") as auth, \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*stop before request"):
                runpy.run_path(str(script), run_name="__main__")
            auth.assert_called_once_with(env_file=str(config_file))
            self.assertEqual(data_client.get_stock_latest_quote.call_args.args[0].feed, DataFeed.SIP)
            sdk.create_data_client.assert_called_once_with(credentials=None)

    def test_live_prices_uses_file_trade_keys_for_iex(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_prices.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            sdk = Mock()
            sdk.create_data_client.return_value.get_stock_latest_quote.side_effect = RuntimeError("stop before request")
            with patch("sys.argv", [str(script), "SPY", "--config_file", str(config)]), \
                    patch("MachineTrader.helpers.auth.AccountAuth") as auth, \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*stop before request"):
                runpy.run_path(str(script), run_name="__main__")
            auth.assert_not_called()
            sdk.create_data_client.assert_called_once_with(credentials=("file-key", "file-secret"))

    def test_live_prices_prints_invalid_quotes_and_trades(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_prices.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            for price_type in ("quote", "trade"):
                with self.subTest(price_type=price_type):
                    sdk = Mock()
                    client = sdk.create_data_client.return_value
                    client.get_stock_latest_quote.return_value = {
                        "SPY": Mock(ask_price=0, bid_price=-1),
                        "QQQ": Mock(ask_price=None, bid_price=100),
                        "IWM": Mock(ask_price=729.1, bid_price=729.03),
                    }
                    client.get_stock_latest_trade.return_value = {
                        "SPY": Mock(price=0, size=1),
                        "QQQ": Mock(price=None, size=2),
                        "IWM": Mock(price=729.05, size=3),
                    }
                    client.get_stock_latest_bar.return_value = {
                        symbol: Mock(model_dump=Mock(return_value={"close": 0}))
                        for symbol in ("SPY", "QQQ", "IWM")
                    }
                    with patch("sys.argv", [str(script), "SPY", "QQQ", "IWM", "--type", price_type, "--config_file", str(config)]), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            patch("builtins.print") as output:
                        runpy.run_path(str(script), run_name="__main__")
                    lines = [str(call.args[0]) for call in output.call_args_list if call.args]
                    expected = (
                        ["SPY: Bid = -1, Ask = 0", "QQQ: Bid = 100, Ask = None",
                         "IWM: Bid = 729.03, Ask = 729.1"]
                        if price_type == "quote" else
                        ["Latest trade price for SPY: Price = 0, Size = 1",
                         "Latest trade price for QQQ: Price = None, Size = 2"]
                    )
                    for line in expected:
                        self.assertIn(line, lines)
                    self.assertIn("Finished getting live prices", lines)

    def test_live_prices_stops_on_missing_symbol_without_fallback(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_prices.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            sdk = Mock()
            client = sdk.create_data_client.return_value
            client.get_stock_latest_quote.return_value = {}
            with patch("sys.argv", [str(script), "SPY", "--config_file", str(config)]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*SPY"):
                runpy.run_path(str(script), run_name="__main__")
            client.get_stock_latest_bar.assert_not_called()

    def test_historical_bars_use_feed_from_env_file(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_historical_bars.py"
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "config.env"
            env_file.write_text("DATA_FEED=sip\nSTRATEGY_SYMBOLS=SPY\n")
            client = Mock()
            client.get_stock_bars.side_effect = RuntimeError("stop before request")
            argv = [str(script), "--config_file", str(env_file)]
            with patch("sys.argv", argv), \
                    patch.dict("os.environ", {"DATA_KEY": "sip-key", "DATA_SECRET": "sip-secret"}), \
                    patch("alpaca.data.StockHistoricalDataClient", return_value=client) as factory, \
                    patch("dotenv.load_dotenv"), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*stop before request"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(client.get_stock_bars.call_args.args[0].feed, DataFeed.SIP)
            factory.assert_called_once_with("sip-key", "sip-secret")

    def test_historical_scripts_use_file_trade_keys_for_iex(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        cases = {
            "get_historical_bars.py": "alpaca.data.StockHistoricalDataClient",
            "get_historical_prices.py": "alpaca.data.historical.StockHistoricalDataClient",
            "get_bars_calc.py": "alpaca.data.StockHistoricalDataClient",
            "get_min_bars_alpaca.py": "alpaca.data.StockHistoricalDataClient",
        }
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\nSTRATEGY_SYMBOLS=SPY\n")
            for name, client_path in cases.items():
                with self.subTest(script=name):
                    with patch("sys.argv", [str(scripts / name), "--config_file", str(config)]), \
                            patch.dict("os.environ", {"DATA_KEY": "stale", "DATA_SECRET": "stale"}), \
                            patch(client_path, side_effect=RuntimeError("stop before request")) as factory, \
                            self.assertRaisesRegex(RuntimeError, "stop before request"):
                        runpy.run_path(str(scripts / name), run_name="__main__")
                    factory.assert_called_once_with("file-key", "file-secret")

    def test_historical_minute_bars_fails_on_api_error(self):
        from alpaca.common.exceptions import APIError

        script = Path(__file__).resolve().parents[1] / "scripts" / "get_min_bars_alpaca.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\nSTRATEGY_SYMBOLS=SPY\n")
            client = Mock()
            client.get_stock_bars.side_effect = APIError('{"code":401,"message":"unauthorized"}')
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch("alpaca.data.StockHistoricalDataClient", return_value=client), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*unauthorized"):
                runpy.run_path(str(script), run_name="__main__")

    def test_rangebars_uses_file_trade_keys_for_iex(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_rangebars.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch("alpaca.data.historical.StockHistoricalDataClient",
                          side_effect=RuntimeError("stop before request")) as client, \
                    patch.dict("os.environ", {"ALPACA_API_KEY": "stale", "ALPACA_SECRET_KEY": "stale"}), \
                    self.assertRaisesRegex(RuntimeError, "stop before request"):
                runpy.run_path(str(script), run_name="__main__")
            client.assert_called_once_with("file-key", "file-secret", url_override=None)

    def test_rangebars_requests_monthly_bars_and_saves_csv(self):
        import pandas as pd

        script = Path(__file__).resolve().parents[1] / "scripts" / "get_rangebars.py"
        for feed, credentials in (("iex", ("trade-key", "trade-secret")),
                                  ("sip", ("data-key", "data-secret"))):
            with self.subTest(feed=feed), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "config.env"
                log_dir = Path(directory) / "logs"
                config.write_text(
                    f"LOG_DIR={log_dir}\nALPACA_TRADE_KEY=trade-key\n"
                    "ALPACA_TRADE_SECRET=trade-secret\nALPACA_API_KEY=data-key\n"
                    "ALPACA_SECRET_KEY=data-secret\nRANGEBARS_START_DATE=2024-02-01T00:00:00Z\n"
                    "RANGEBARS_END_DATE=2024-05-01T00:00:00Z\nRANGEBARS_OUTPUT_FILE=bars.csv\n"
                    "APCA_API_DATA_URL=https://example.test/\n"
                )
                client = Mock()
                client.get_stock_bars.return_value.df = pd.DataFrame(
                    [{"open": 100.0, "close": 101.0}]
                )
                with patch("sys.argv", [str(script), "SPY", "--feed", feed, "--config_file", str(config)]), \
                        patch.dict("os.environ", {}, clear=True), \
                        patch("alpaca.data.historical.StockHistoricalDataClient", return_value=client) as factory, \
                        patch("builtins.print"):
                    runpy.run_path(str(script), run_name="__main__")
                factory.assert_called_once_with(*credentials, url_override="https://example.test")
                request = client.get_stock_bars.call_args.args[0]
                self.assertEqual(request.symbol_or_symbols, "SPY")
                self.assertEqual(str(request.timeframe), "1Month")
                self.assertEqual(request.feed, DataFeed(feed))
                self.assertEqual(request.start.isoformat(), "2024-02-01T00:00:00+00:00")
                self.assertEqual(request.end.isoformat(), "2024-05-01T00:00:00+00:00")
                self.assertEqual(pd.read_csv(log_dir / "bars.csv").to_dict("records"),
                                 [{"open": 100.0, "close": 101.0}])

    def test_rangebars_uses_latest_sdk_response_and_error_handling(self):
        import pandas as pd
        from alpaca.common.exceptions import APIError
        from alpaca.data.historical import StockHistoricalDataClient

        script = Path(__file__).resolve().parents[1] / "scripts" / "get_rangebars.py"
        response = {"bars": {"SPY": [{
            "t": "2024-02-01T00:00:00Z", "o": 100, "h": 102, "l": 99,
            "c": 101, "v": 1000, "n": 10, "vw": 100.5,
        }]}, "next_page_token": None}
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"LOG_DIR={directory}\nALPACA_TRADE_KEY=test-key\n"
                "ALPACA_TRADE_SECRET=test-secret\n"
            )
            with patch("sys.argv", [str(script), "SPY", "--config_file", str(config)]), \
                    patch.dict("os.environ", {}, clear=True), \
                    patch.object(StockHistoricalDataClient, "get", return_value=response) as get, \
                    patch("builtins.print"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(get.call_args.kwargs["path"], "/stocks/bars")
            self.assertEqual(get.call_args.kwargs["data"]["symbols"], "SPY")
            self.assertEqual(pd.read_csv(Path(directory) / "AAPL_bars.csv")["close"].tolist(), [101.0])

            with patch("sys.argv", [str(script), "SPY", "--config_file", str(config)]), \
                    patch.dict("os.environ", {}, clear=True), \
                    patch.object(StockHistoricalDataClient, "get",
                                 side_effect=APIError('{"code":401,"message":"unauthorized"}')), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*unauthorized"):
                runpy.run_path(str(script), run_name="__main__")

    def test_live_bars_raw_request_uses_file_trade_keys(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_bars.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\nSTRATEGY_SYMBOLS=SPY\n")
            sdk = Mock()
            sdk.create_data_client.return_value.get_stock_latest_quote.return_value = {"SPY": Mock(ask_price=101, bid_price=100)}
            sdk.create_data_client.return_value.get_stock_latest_bar.return_value = {
                "SPY": Mock(model_dump=Mock(return_value={key: 1 for key in ("open", "high", "low", "close", "volume", "vwap")}))
            }
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch("requests.get", side_effect=RuntimeError("stop before request")) as request, \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*stop before request"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(request.call_args.kwargs["headers"], {
                "APCA-API-KEY-ID": "file-key", "APCA-API-SECRET-KEY": "file-secret",
            })
            self.assertEqual(request.call_args.kwargs["params"]["feed"], "iex")

    def test_live_bars_prints_invalid_and_missing_prices(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_bars.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            for ask, bid in ((0, -1), (None, 0)):
                with self.subTest(ask=ask, bid=bid):
                    sdk = Mock()
                    client = sdk.create_data_client.return_value
                    client.get_stock_latest_quote.return_value = {"SPY": Mock(ask_price=ask, bid_price=bid)}
                    bar = {"open": 0, "high": None, "low": -1, "close": 0, "volume": 0}
                    client.get_stock_latest_bar.return_value = {"SPY": Mock(model_dump=Mock(return_value=bar))}
                    client.get_stock_bars.return_value.data = {"SPY": [Mock(model_dump=Mock(return_value=bar))]}
                    response = Mock()
                    response.json.return_value = {"bars": {"SPY": {"o": 0, "h": None, "l": -1, "c": 0, "v": 0}}}
                    with patch("sys.argv", [str(script), "SPY", "--config_file", str(config)]), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            patch("requests.get", return_value=response), \
                            patch("builtins.print") as output:
                        runpy.run_path(str(script), run_name="__main__")
                    lines = [str(call.args[0]) for call in output.call_args_list if call.args]
                    self.assertIn(f"Latest quotes for SPY: Ask = {ask}, Bid = {bid}", lines)
                    for prefix in ("Prices:", "Endpoint prices:", "SDK price:"):
                        self.assertTrue(any(line.startswith(prefix) and "VWAP: None" in line for line in lines))
                    client.get_stock_bars.assert_called_once()

    def test_live_bars_fetches_multiple_symbols_from_cli_config_and_csv(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_bars.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\n"
                "ALPACA_TRADE_SECRET=file-secret\nSTRATEGY_SYMBOLS=SPY,QQQ\n"
            )
            symbol_file = Path(directory) / "symbols.csv"
            symbol_file.write_text("symbol\nQQQ\nSPY\n")
            sdk = Mock()
            client = sdk.create_data_client.return_value
            client.get_stock_latest_quote.return_value = {
                symbol: Mock(ask_price=101, bid_price=100) for symbol in ("SPY", "QQQ")
            }
            client.get_stock_latest_bar.return_value = {
                symbol: Mock(model_dump=Mock(return_value={"open": 100, "close": 101}))
                for symbol in ("SPY", "QQQ")
            }
            client.get_stock_bars.return_value.data = {
                symbol: [Mock(model_dump=Mock(return_value={"open": 100, "close": 101}))]
                for symbol in ("SPY", "QQQ")
            }
            response = Mock()
            response.json.return_value = {
                "bars": {symbol: {"o": 100, "c": 101} for symbol in ("SPY", "QQQ")}
            }
            cases = [
                (["QQQ", "SPY"], ["QQQ", "SPY"]),
                ([], ["SPY", "QQQ"]),
                (["--symbol-file-name", str(symbol_file)], ["QQQ", "SPY"]),
            ]
            for arguments, expected in cases:
                with self.subTest(arguments=arguments), \
                        patch("sys.argv", [str(script), *arguments, "--config_file", str(config)]), \
                        patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                        patch("requests.get", return_value=response) as request, \
                        patch("builtins.print") as output:
                    runpy.run_path(str(script), run_name="__main__")
                for method in (client.get_stock_latest_quote, client.get_stock_latest_bar, client.get_stock_bars):
                    params = method.call_args.args[0]
                    self.assertEqual(params.symbol_or_symbols, expected)
                    self.assertEqual(params.feed, DataFeed.IEX)
                self.assertIsNone(client.get_stock_bars.call_args.args[0].limit)
                self.assertEqual(request.call_args.kwargs["params"]["symbols"], ",".join(expected))
                lines = [str(call.args[0]) for call in output.call_args_list if call.args]
                for symbol in expected:
                    self.assertTrue(any(line.startswith(f"Latest quotes for {symbol}:") for line in lines))
                    for prefix in ("Prices:", "Endpoint prices:", "SDK price:"):
                        self.assertTrue(any(line.startswith(f"{prefix} {symbol},") for line in lines))

            paths = list(Path(directory).glob("prices_live__*.csv"))
            self.assertEqual(len(paths), 1)
            with paths[0].open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["Symbol"] for row in rows], ["QQQ", "SPY", "SPY", "QQQ", "QQQ", "SPY"])
            self.assertTrue(all(row["Type"] == "quote" for row in rows))

    def test_live_bars_reports_missing_symbol_without_partial_latest_csv(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_bars.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            sdk = Mock()
            client = sdk.create_data_client.return_value
            client.get_stock_latest_quote.return_value = {
                symbol: Mock(ask_price=101, bid_price=100) for symbol in ("SPY", "QQQ")
            }
            client.get_stock_latest_bar.return_value = {"SPY": Mock(model_dump=Mock(return_value={"close": 100}))}
            with patch("sys.argv", [str(script), "SPY", "QQQ", "--config_file", str(config)]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*QQQ"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(list(Path(directory).glob("prices_live__*.csv")), [])

    def test_live_scripts_append_latest_bars_to_shared_daily_csv(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 12, 20, 12, tzinfo=tz)

        with tempfile.TemporaryDirectory() as directory:
            log_dir = Path(directory) / "logs"
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={log_dir}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            sdk = Mock()
            client = sdk.create_data_client.return_value
            client.get_stock_latest_quote.return_value = {
                "SPY": Mock(ask_price=0, bid_price=100),
                "QQQ": Mock(ask_price=101, bid_price=99),
            }
            client.get_stock_latest_trade.return_value = {
                "SPY": Mock(price=100, size=1),
                "QQQ": Mock(price=101, size=2),
            }
            timestamp = FixedDatetime(2026, 12, 18, 21, 0, tzinfo=timezone.utc)
            spy_bar = {"timestamp": timestamp, "open": 100, "high": 102, "low": 99,
                       "close": 101, "volume": 500, "vwap": 100.5}
            qqq_bar = {"timestamp": timestamp, "open": 0, "high": None, "low": -1,
                       "close": 0, "volume": 0, "vwap": None}
            client.get_stock_latest_bar.return_value = {
                "SPY": Mock(model_dump=Mock(return_value=spy_bar)),
                "QQQ": Mock(model_dump=Mock(return_value=qqq_bar)),
            }
            client.get_stock_bars.return_value.data = {"SPY": [Mock(model_dump=Mock(return_value=spy_bar))]}
            response = Mock()
            response.json.return_value = {"bars": {"SPY": {"o": 100, "h": 102, "l": 99,
                                                              "c": 101, "v": 500, "vw": 100.5}}}
            bars_script = scripts / "get_live_bars.py"
            prices_script = scripts / "get_live_prices.py"
            with patch("MachineTrader.helpers.file_handlers.datetime", FixedDatetime), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch("requests.get", return_value=response), patch("builtins.print"):
                with patch("sys.argv", [str(bars_script), "SPY", "--config_file", str(config)]):
                    runpy.run_path(str(bars_script), run_name="__main__")
                for price_type in ("quote", "trade"):
                    with patch("sys.argv", [str(prices_script), "SPY", "QQQ", "--type", price_type, "--config_file", str(config)]):
                        runpy.run_path(str(prices_script), run_name="__main__")

            path = log_dir / "prices_live__20261220.csv"
            with path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, ["Symbol", "Timestamp", "Type", "Open", "High", "Low", "Close", "Volume", "VWAP"])
                rows = list(reader)
            self.assertEqual([row["Symbol"] for row in rows], ["SPY", "SPY", "QQQ", "SPY", "QQQ"])
            self.assertEqual([row["Type"] for row in rows], ["quote", "quote", "quote", "trade", "trade"])
            self.assertEqual(rows[0], {
                "Symbol": "SPY", "Timestamp": "2026-12-18T21:00:00+00:00", "Type": "quote", "Open": "100",
                "High": "102", "Low": "99", "Close": "101", "Volume": "500", "VWAP": "100.5",
            })
            self.assertEqual((rows[2]["Open"], rows[2]["High"], rows[2]["Low"], rows[2]["VWAP"]),
                             ("0", "", "-1", ""))
            self.assertEqual(client.get_stock_latest_bar.call_count, 3)
            self.assertEqual(client.get_stock_latest_bar.call_args.args[0].feed, DataFeed.IEX)

    def test_live_prices_rejects_missing_bars_and_incompatible_csv(self):
        from MachineTrader.helpers.file_handlers import append_live_price_bars

        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_prices.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            sdk = Mock()
            client = sdk.create_data_client.return_value
            client.get_stock_latest_quote.return_value = {
                symbol: Mock(ask_price=101, bid_price=100) for symbol in ("SPY", "QQQ")
            }
            client.get_stock_latest_bar.return_value = {"SPY": Mock(model_dump=Mock(return_value={"close": 100}))}
            with patch("sys.argv", [str(script), "SPY", "QQQ", "--config_file", str(config)]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    self.assertRaisesRegex(SystemExit, "Alpaca market data error.*QQQ"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(list(Path(directory).glob("prices_live__*.csv")), [])

            path = Path(directory) / f"prices_live__{datetime.now(ZoneInfo('America/New_York')):%Y%m%d}.csv"
            path.write_text("wrong,columns\nold,data\n")
            with self.assertRaisesRegex(ValueError, "Unexpected CSV columns"):
                append_live_price_bars(config, {"SPY": {"close": 100}}, price_type="quote")
            self.assertEqual(path.read_text(), "wrong,columns\nold,data\n")

    def test_live_price_csv_concurrent_migration_and_appends(self):
        from MachineTrader.helpers.file_handlers import append_live_price_bars

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\n")
            path = Path(directory) / f"prices_live__{datetime.now(ZoneInfo('America/New_York')):%Y%m%d}.csv"
            path.write_text("Symbol,Timestamp,Open,High,Low,Close,Volume,VWAP\nSPY,old,1,2,0,1,5,1.5\n")
            with ThreadPoolExecutor(max_workers=8) as executor:
                paths = list(executor.map(
                    lambda number: append_live_price_bars(
                        config, {f"S{number}": {"close": number}},
                        price_type="trade" if number % 2 else "quote",
                    ),
                    range(20),
                ))
            self.assertEqual(len(set(paths)), 1)
            with paths[0].open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(rows[0], {
                "Symbol": "SPY", "Timestamp": "old", "Type": "", "Open": "1", "High": "2",
                "Low": "0", "Close": "1", "Volume": "5", "VWAP": "1.5",
            })
            self.assertEqual({row["Symbol"] for row in rows[1:]}, {f"S{number}" for number in range(20)})
            self.assertEqual(len(rows), 21)
            for row in rows[1:]:
                number = int(row["Symbol"][1:])
                self.assertEqual(row["Type"], "trade" if number % 2 else "quote")

    def test_live_price_csv_migration_failure_preserves_existing_file(self):
        from MachineTrader.helpers.file_handlers import append_live_price_bars

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\n")
            path = Path(directory) / f"prices_live__{datetime.now(ZoneInfo('America/New_York')):%Y%m%d}.csv"
            old_data = "Symbol,Timestamp,Open,High,Low,Close,Volume,VWAP\nSPY,old,1,2,0,1,5,1.5\n"
            path.write_text(old_data)
            with patch("MachineTrader.helpers.file_handlers.os.replace", side_effect=OSError("disk error")):
                with self.assertRaisesRegex(OSError, "disk error"):
                    append_live_price_bars(config, {"QQQ": {"close": 100}}, price_type="trade")
            self.assertEqual(path.read_text(), old_data)
            self.assertEqual(list(Path(directory).glob(f".{path.name}.*")), [path.with_name(f".{path.name}.lock")])
            with self.assertRaisesRegex(ValueError, "Invalid live price type"):
                append_live_price_bars(config, {"QQQ": {"close": 100}}, price_type="other")

    def test_hold_overnight_sends_selected_feed_with_snapshot(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "hold_overnight.py"
        namespace = runpy.run_path(str(script))
        get_price = namespace["get_stock_price"]
        response = Mock()
        response.json.return_value = {"latestTrade": {"p": 100}}
        with patch.dict(get_price.__globals__, {"_DATA_FEED": "sip"}), \
                patch("requests.get", return_value=response) as request:
            self.assertEqual(get_price("SPY"), 100.0)
        self.assertEqual(request.call_args.kwargs["params"], {"feed": "sip"})

    def test_hold_overnight_stops_without_order_on_data_error(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "hold_overnight.py"
        buy = runpy.run_path(str(script))["buy_positions"]
        shutdown = threading.Event()
        post = Mock()
        with patch.dict(buy.__globals__, {
            "TICKERS": ["SPY"], "QTY_BY_TICKER": {"SPY": 1}, "_bought_today": False,
            "_shutdown": shutdown, "_data_failure": None, "_post": post,
        }), patch("requests.get", side_effect=requests.HTTPError("401 Unauthorized")):
            buy()
            self.assertTrue(shutdown.is_set())
            self.assertIn("401 Unauthorized", buy.__globals__["_data_failure"])
        post.assert_not_called()

    def test_hold_overnight_uses_config_file_for_authentication(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "hold_overnight.py"
        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.env"
            config_file.write_text("DATA_FEED=sip\n")
            argv = [str(script), "SPY", "1", "--config_file", str(config_file)]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.auth.AccountAuth",
                          side_effect=RuntimeError("stop before authentication")) as auth, \
                    self.assertRaisesRegex(RuntimeError, "stop before authentication"):
                runpy.run_path(str(script), run_name="__main__")
            auth.assert_called_once_with(env_file=str(config_file))

    def test_hold_overnight_uses_iex_trade_keys_for_data_headers(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "hold_overnight.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            main = runpy.run_path(str(script))["main"]
            auth = Mock()
            auth.resolve_alpaca_credentials.return_value = ("trade", "secret", "other", "other-secret")
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch.dict(main.__globals__, {"AccountAuth": Mock(return_value=auth)}), \
                    patch.object(main.__globals__["log"], "info", side_effect=RuntimeError("stop before trading")):
                with self.assertRaisesRegex(RuntimeError, "stop before trading"):
                    main()
                headers = main.__globals__["_DATA_HEADERS"]
                self.assertEqual(headers["apca-api-key-id"], "file-key")
                self.assertEqual(headers["apca-api-secret-key"], "file-secret")

    def test_liquidation_fallback_uses_iex_trade_credentials(self):
        from MachineTrader.helpers.liquidation_limit import _fetch_alpaca_fallback_data

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n")
            sdk = Mock()
            with patch("MachineTrader.helpers.liquidation_limit.latest_alpaca_market_data_with_feed_fallback",
                       return_value=(DataFeed.IEX, None, {}, {})):
                _fetch_alpaca_fallback_data(["SPY"], env_file=str(config), alpaca_sdk=sdk,
                                            data_client=None, selected_feed=DataFeed.IEX, print_fn=Mock())
            self.assertEqual(sdk.create_data_client.call_args.kwargs["credentials"], ("file-key", "file-secret"))

    def test_liquidation_passes_resolved_feed_to_market_data(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "liquidate_positions_limit.py"
        with tempfile.TemporaryDirectory() as directory:
            env_file = Path(directory) / "config.env"
            env_file.write_text("DATA_FEED=sip\n")
            argv = [str(script), "--config_file", str(env_file), "--feed", "iex"]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.liquidation_limit.liquidate_positions_with_limit_loop",
                          return_value={}) as liquidate:
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(liquidate.call_args.kwargs["selected_feed"], DataFeed.IEX)
            self.assertEqual(liquidate.call_args.kwargs["env_file"], str(env_file))


class AssetMigrationTests(unittest.TestCase):
    @staticmethod
    def asset():
        from alpaca.trading.models import Asset

        return Asset.model_validate({
            "id": "00000000-0000-0000-0000-000000000001",
            "class": "us_equity",
            "exchange": "NYSE",
            "symbol": "SPY",
            "name": "Example asset",
            "status": "active",
            "tradable": True,
            "marginable": True,
            "shortable": True,
            "fractionable": True,
            "borrow_status": "easy_to_borrow",
        })

    def test_asset_scripts_use_active_filter_and_preserve_outputs(self):
        import pandas as pd
        from alpaca.trading.enums import AssetStatus

        scripts = Path(__file__).resolve().parents[1] / "scripts"
        for name in ("get_all_tickers.py", "get_equities.py"):
            with self.subTest(script=name), tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "config.env"
                log_dir = Path(directory) / "logs"
                config.write_text(
                    f"LOG_DIR={log_dir}\nALPACA_TRADE_KEY=test-key\n"
                    "ALPACA_TRADE_SECRET=test-secret\nALPACA_BASE_URL=https://example.test\n"
                )
                client = Mock()
                client.get_all_assets.return_value = [self.asset()]
                connection = Mock()
                cursor = connection.cursor.return_value
                mysql = types.ModuleType("mysql")
                mysql.connector = types.ModuleType("mysql.connector")
                mysql.connector.connect = Mock(return_value=connection)
                script = scripts / name
                with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                        patch.dict("os.environ", {}, clear=True), \
                        patch.dict("sys.modules", {"mysql": mysql, "mysql.connector": mysql.connector}), \
                        patch("MachineTrader.helpers.assets.TradingClient", return_value=client) as factory, \
                        patch("builtins.print"):
                    runpy.run_path(str(script), run_name="__main__")

                factory.assert_called_once_with(
                    "test-key", "test-secret", url_override="https://example.test"
                )
                self.assertEqual(client.get_all_assets.call_args.args[0].status, AssetStatus.ACTIVE)
                if name == "get_all_tickers.py":
                    self.assertEqual(pd.read_csv(log_dir / "active_tickers.csv")["Ticker"].tolist(), ["SPY"])
                else:
                    sql = cursor.execute.call_args_list[1].args[0]
                    self.assertIn("'SPY'", sql)
                    self.assertIn("'NYSE'", sql)
                    self.assertIn("'active'", sql)
                    self.assertIn("'True'", sql)
                    self.assertNotIn("AssetExchange.", sql)
                    self.assertNotIn("AssetStatus.", sql)
                    self.assertEqual(connection.commit.call_count, 2)

    def test_active_assets_rejects_missing_credentials_and_invalid_response(self):
        from MachineTrader.helpers.assets import fetch_active_assets

        with self.assertRaisesRegex(ValueError, "Missing ALPACA_TRADE_KEY"):
            fetch_active_assets("", "", "https://example.test")
        client = Mock()
        client.get_all_assets.return_value = {}
        with patch("MachineTrader.helpers.assets.TradingClient", return_value=client):
            with self.assertRaisesRegex(ValueError, "invalid active-assets response"):
                fetch_active_assets("key", "secret", "https://example.test")

    def test_active_assets_serializes_filter_with_latest_sdk(self):
        from alpaca.trading.client import TradingClient
        from MachineTrader.helpers.assets import fetch_active_assets

        payload = self.asset().model_dump(by_alias=True, mode="json")
        with patch.object(TradingClient, "get", return_value=[payload]) as get:
            assets = fetch_active_assets("key", "secret", "https://example.test")
        get.assert_called_once_with("/assets", {"status": "active"})
        self.assertEqual(assets[0].symbol, "SPY")


class AccountConfigurationTests(unittest.TestCase):
    def test_account_info_saves_configuration_without_missing_sdk_fields(self):
        import csv

        from alpaca.trading.client import TradingClient
        from alpaca.trading.models import TradeAccount
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_account_info.py"
        config_response = {
            "fractional_trading": True,
            "max_margin_multiplier": "4",
            "no_shorting": False,
            "suspend_trade": False,
            "trade_confirm_email": "all",
            "ptp_no_exception_entry": False,
            "new_server_field": "retained",
        }
        account = TradeAccount.model_construct(
            id="account-1",
            status="ACTIVE",
            equity="1000",
            buying_power="2000",
            cash="1000",
        )
        client = TradingClient("test-key", "test-secret")
        sdk = Mock()
        sdk.get_trading_client.return_value = client

        with tempfile.TemporaryDirectory() as directory:
            config_file = Path(directory) / "config.env"
            log_dir = Path(directory) / "logs"
            config_file.write_text(f"LOG_DIR={log_dir}\n")
            with patch.object(client, "get", return_value=config_response) as get, \
                    patch.object(client, "get_account", return_value=account), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch("sys.argv", [str(script), "--config_file", str(config_file)]), \
                    patch("builtins.print") as output:
                self.assertFalse(client.get_account_configurations().no_shorting)
                get.reset_mock()
                runpy.run_path(str(script), run_name="__main__")

            get.assert_called_once_with("/account/configurations")
            sdk.create_trade_clients.assert_called_once_with(env_file=str(config_file))
            output.assert_any_call("Fractional trading:", True)
            output.assert_any_call("Margin multiplier:", "4")
            output.assert_any_call("No shorting:", False)
            output.assert_any_call("Portfolio Value:", "1000")
            self.assertEqual(len(list(log_dir.glob("account_info_*.csv"))), 1)
            config_paths = list(log_dir.glob("config_info_*.csv"))
            self.assertEqual(len(config_paths), 1)
            with config_paths[0].open(newline="") as stream:
                rows = list(csv.reader(stream))
            self.assertEqual(rows[0], ["0", "1"])
            self.assertEqual(dict(rows[1:]), {key: str(value) for key, value in config_response.items()})

    def test_account_monitor_handles_omitted_deprecated_metrics(self):
        from alpaca.trading.models import TradeAccount
        from MachineTrader.helpers.account_data import fetch_account_data

        fields = {
            "id": "00000000-0000-0000-0000-000000000001",
            "account_number": "test-account",
            "status": "ACTIVE",
            "currency": "USD",
            "buying_power": "1000",
            "regt_buying_power": "900",
            "non_marginable_buying_power": "800",
            "cash": "500",
            "accrued_fees": "0",
            "equity": "750",
            "last_equity": "700",
        }
        client = Mock()
        client.get_all_positions.return_value = []
        for extra in ({}, {"daytrading_buying_power": "400", "pattern_day_trader": True,
                           "daytrade_count": 2, "portfolio_value": "755"}):
            with self.subTest(extra=bool(extra)):
                client.get_account.return_value = TradeAccount.model_validate({**fields, **extra})
                result = fetch_account_data(client)
                self.assertIsNotNone(result)
                self.assertEqual(result["daytrading_buying_power"], 400.0 if extra else None)
                self.assertEqual(result["pattern_day_trader"], True if extra else None)
                self.assertEqual(result["daytrade_count"], 2 if extra else None)
                self.assertEqual(result["portfolio_value"], 755.0 if extra else 750.0)

    def test_account_configuration_preserves_legacy_fields(self):
        from MachineTrader.helpers.account_data import fetch_account_configuration

        config = {
            "fractional_trading": True,
            "max_margin_multiplier": "2",
            "no_shorting": False,
            "dtbp_check": "both",
            "pdt_check": "entry",
        }
        client = Mock()
        client.get.return_value = config
        self.assertEqual(fetch_account_configuration(client), config)
        client.get.assert_called_once_with("/account/configurations")

    def test_account_configuration_surfaces_invalid_responses_and_errors(self):
        from MachineTrader.helpers.account_data import fetch_account_configuration

        client = Mock()
        client.get.return_value = []
        with self.assertRaisesRegex(ValueError, "response must be an object"):
            fetch_account_configuration(client)
        client.get.return_value = {"fractional_trading": True}
        with self.assertRaisesRegex(ValueError, "max_margin_multiplier, no_shorting"):
            fetch_account_configuration(client)
        client.get.side_effect = RuntimeError("request failed")
        with self.assertRaisesRegex(RuntimeError, "request failed"):
            fetch_account_configuration(client)


class ScriptSymbolTests(unittest.TestCase):
    def test_account_data_helpers_append_in_log_dir(self):
        from MachineTrader.helpers.account_data import account_data_filename, append_account_data_csv

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            log_dir = Path(directory) / "logs"
            config.write_text(f"LOG_DIR={log_dir}\n")
            filename = account_data_filename(str(config))
            self.assertEqual(Path(filename).parent, log_dir)
            first = append_account_data_csv({"timestamp": "now", "equity": 100}, str(config))
            second = append_account_data_csv({"timestamp": "later", "equity": 101}, str(config))
            self.assertEqual(first, second)
            frame = __import__("pandas").read_csv(second)
            self.assertEqual(len(frame), 2)

    def test_get_scripts_require_config_and_resolve_log_dir(self):
        from MachineTrader.helpers.parse_args import add_config_file_argument, resolve_output_path

        parser = argparse.ArgumentParser()
        add_config_file_argument(parser, include_symbol_file=False, required=True)
        with self.assertRaises(SystemExit):
            parser.parse_args([])
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            log_dir = Path(directory) / "logs"
            config.write_text(f"LOG_DIR={log_dir}\n")
            self.assertEqual(
                resolve_output_path(config, "account_data_20261220.csv"),
                log_dir / "account_data_20261220.csv",
            )

    def test_script_blotter_uses_config_log_dir_and_appends_rows(self):
        from MachineTrader.helpers.file_handlers import (
            append_script_trade_blotter_row,
            refresh_order_daily_file_names,
        )

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            log_dir = Path(directory) / "logs"
            config.write_text(f"LOG_DIR={log_dir}\n")
            names = refresh_order_daily_file_names(".", config_file=config)
            self.assertEqual(names["submits_file"], names["fills_file"])
            self.assertEqual(names["submits_file"], names["blotter_file"])
            self.assertEqual(Path(names["blotter_file"]).parent, log_dir)
            append_script_trade_blotter_row(names["blotter_file"], {"symbol": "SPY", "qty": 1}, event_type="submission")
            append_script_trade_blotter_row(names["blotter_file"], {"symbol": "SPY", "filled_qty": 1}, event_type="confirmation")
            import csv
            with open(names["blotter_file"], newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["event"] for row in rows], ["submission", "confirmation"])
            self.assertEqual(rows[0]["symbol"], "SPY")
            self.assertEqual(rows[1]["filled_qty"], "1")

    def test_strategy_blotter_uses_strategy_name(self):
        from MachineTrader.helpers.file_handlers import create_daily_file_names

        with tempfile.TemporaryDirectory() as directory:
            names = create_daily_file_names("Ladder", directory)
            blotter = Path(names["blotter_file"])
            self.assertEqual(blotter.name, f"Ladder_blotter_{datetime.now().strftime('%Y%m%d')}.csv")
            self.assertEqual(names["submits_file"], names["fills_file"])
            self.assertEqual(names["submits_file"], names["blotter_file"])

    def test_momentum_eod_report_rows_use_their_tickers(self):
        from MachineTrader.helpers.file_handlers import write_eod_report_if_needed

        with tempfile.TemporaryDirectory() as directory:
            driver = types.SimpleNamespace(
                strategy_params={"strategy_name": "Momentum", "log_dir_name": directory},
                _momentum_strategy_name="Momentum",
                _eod_report_written_days=set(),
                required_symbols={"SPY", "QQQ"},
                _daily_total_pnl_high=10,
                _daily_total_pnl_low=-2,
                _submitted_order_count_by_symbol={"SPY": 3, "QQQ": 1},
                _collect_submitted_order_statuses_by_id=Mock(return_value={}),
                _collect_accepted_order_counts_by_symbol=Mock(return_value={"SPY": 2, "QQQ": 1}),
                _collect_cancelled_order_counts_by_symbol=Mock(return_value={}),
                _collect_rejected_order_counts_by_symbol=Mock(return_value={}),
                _timestamp_from_bar_or_now=Mock(return_value="2026-12-20 16:00:00"),
                _safe_float=lambda value, default=0.0: float(value) if value is not None else default,
            )
            write_eod_report_if_needed(
                driver,
                (2026, 12, 20, 16, 0),
                {"realized_pnl_local": 1, "unrealized_pnl_total": 2},
                {"SPY": {"qty": 3}, "QQQ": {"qty": -2}},
            )
            with (Path(directory) / "Momentum_EODreports.csv").open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(
                [(row["symbol"], row["ending_shares"], row["num_submits"]) for row in rows],
                [("QQQ", "-2.0", "1"), ("SPY", "3.0", "3")],
            )
            self.assertEqual({row["timestamp"] for row in rows}, {"2026-12-20 16:00:00"})

    def test_exchange_close_handles_early_close_holidays_and_calendar_errors(self):
        from MachineTrader.helpers.markets import Markets

        markets = Markets()
        self.assertEqual(markets.get_close_time(date(2026, 12, 23)), time(16))
        self.assertEqual(markets.get_close_time(date(2026, 11, 27)), time(13))
        self.assertEqual(markets.get_session_close(date(2026, 7, 1)).hour, 16)
        self.assertEqual(markets.get_session_close(date(2026, 7, 1)).utcoffset().total_seconds(), -4 * 3600)
        self.assertIsNone(markets.get_session_close(date(2026, 12, 25)))
        self.assertIsNone(markets.get_session_close(date(2026, 12, 20)))
        with patch.object(markets.calendar, "is_session", side_effect=RuntimeError("calendar unavailable")):
            with self.assertRaisesRegex(RuntimeError, "calendar unavailable"):
                markets.get_session_close(date(2026, 12, 23))

    def test_scheduled_eod_report_without_bars_and_with_early_close(self):
        from MachineTrader.helpers.master_driver_core import MasterDriver

        ny = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.csv"
            driver = MasterDriver(
                ["SPY"], [lambda context: None],
                strategy_params={"eod_report_file": str(report), "eod_flatten": False, "end_time": "12:00"},
            )
            driver._collect_submitted_orders_by_id = Mock(return_value={})
            driver._position_queue = {"SPY": [-100.0]}
            driver.latest_symbol_prices = {"SPY": 103.0}
            driver.latest_symbol_timestamps = {"SPY": "2026-11-27 12:00:00"}
            for now in (
                datetime(2026, 11, 27, 13, 4, 59, tzinfo=ny),
                datetime(2026, 12, 20, 17, tzinfo=ny),
                datetime(2026, 12, 25, 17, tzinfo=ny),
            ):
                driver._write_scheduled_eod_report_if_due(now)
            self.assertFalse(report.exists())

            for now in (
                datetime(2026, 11, 27, 13, 5, tzinfo=ny),
                datetime(2026, 11, 27, 14, tzinfo=ny),
            ):
                driver._write_scheduled_eod_report_if_due(now)
            with report.open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["timestamp"], "2026-11-27 13:05:00")
            self.assertEqual(rows[0]["symbol"], "SPY")
            self.assertEqual(float(rows[0]["ending_shares"]), 1.0)
            self.assertEqual(float(rows[0]["total_pnl_close"]), 3.0)

    def test_strategy_end_bar_does_not_write_eod_report(self):
        from MachineTrader.helpers.master_driver_core import MasterDriver

        for refresh_fails in (False, True):
            with self.subTest(refresh_fails=refresh_fails):
                driver = MasterDriver(["SPY"], [lambda context: None])
                driver._reload_strategy_params_from_env = Mock()
                driver._hold_overnight_enabled = Mock(return_value=False)
                driver._minute_session_status = Mock(return_value=("after_end", "09:30", "12:00"))
                driver._is_market_open_now = Mock(return_value=True)
                driver._collect_submitted_orders_by_id = Mock(return_value={})
                driver._reconcile_open_orders_once = Mock()
                driver._refresh_broker_state = Mock(
                    side_effect=RuntimeError("broker unavailable") if refresh_fails else None,
                    return_value=({}, {}),
                )
                driver._warn_if_broker_positions_exist_without_local_queue = Mock()
                driver._write_eod_report_if_needed = Mock()
                driver._claim_eod_trigger = Mock(side_effect=RuntimeError("stop after snapshots"))
                with self.assertRaisesRegex(RuntimeError, "stop after snapshots"):
                    asyncio.run(driver._process_minute((2026, 12, 23, 12, 1), {}))
                driver._write_eod_report_if_needed.assert_not_called()

    def test_failed_eod_write_can_be_retried(self):
        from MachineTrader.helpers.master_driver_core import MasterDriver

        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "report.csv"
            driver = MasterDriver(
                ["SPY"], [lambda context: None],
                strategy_params={"eod_report_file": str(report)},
            )
            driver._collect_submitted_orders_by_id = Mock(return_value={})
            now = datetime(2026, 12, 23, 16, 5, tzinfo=ZoneInfo("America/New_York"))
            with patch("builtins.open", side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    driver._write_scheduled_eod_report_if_due(now)
            self.assertNotIn("2026-12-23", driver._eod_report_written_days)
            driver._write_scheduled_eod_report_if_due(now)
            self.assertIn("2026-12-23", driver._eod_report_written_days)
            self.assertTrue(report.exists())

    def test_scheduled_eod_report_normal_close_and_pair_writer(self):
        from MachineTrader.helpers.master_driver_core import MasterDriver
        from MachineTrader.strategies.master_pairs import MasterPairsDriver

        ny = ZoneInfo("America/New_York")
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "pair.csv"
            driver = MasterDriver(
                ["SPY", "QQQ"], [lambda context: None],
                strategy_params={"eod_report_file": str(report)},
            )
            driver.pair = types.SimpleNamespace(symbol1="SPY", symbol2="QQQ", quantity1=1, quantity2=1)
            driver._write_eod_report_if_needed = types.MethodType(MasterPairsDriver._write_eod_report_if_needed, driver)
            driver._collect_submitted_orders_by_id = Mock(return_value={})
            driver._write_scheduled_eod_report_if_due(datetime(2026, 12, 23, 16, 4, tzinfo=ny))
            self.assertFalse(report.exists())
            driver._write_scheduled_eod_report_if_due(datetime(2026, 12, 23, 16, 5, tzinfo=ny))
            with report.open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(row["symbol"], row["timestamp"]) for row in rows], [
                ("SPY_QQQ", "2026-12-23 16:05:00"),
            ])

    def test_eod_scheduler_retries_failures(self):
        from MachineTrader.helpers.master_driver_core import MasterDriver

        driver = object.__new__(MasterDriver)
        driver._write_scheduled_eod_report_if_due = Mock(side_effect=[OSError("disk full"), asyncio.CancelledError()])
        with patch("MachineTrader.helpers.master_driver_core.print") as log, \
                patch("MachineTrader.helpers.master_driver_core.asyncio.sleep", new_callable=AsyncMock) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(driver._eod_report_loop())
        sleep.assert_awaited_once_with(5.0)
        self.assertIn("disk full", str(log.call_args))

    def test_eod_scheduler_runs_during_preflight_and_stops_with_driver(self):
        from MachineTrader.helpers import master_driver_core

        async def exercise():
            driver = object.__new__(master_driver_core.MasterDriver)
            driver.initialize_clients = Mock()
            driver._load_or_create_position_queue_file = Mock()
            driver._print_startup_configuration = Mock()
            driver._print_heartbeat_csv_path = Mock()
            preflight_started = asyncio.Event()
            reported = asyncio.Event()

            async def waiting_for_preflight():
                preflight_started.set()
                await asyncio.Event().wait()

            driver._run_live_stream = waiting_for_preflight
            driver._write_scheduled_eod_report_if_due = Mock(side_effect=lambda now: reported.set())
            task = asyncio.create_task(driver.run())
            await asyncio.wait_for(preflight_started.wait(), timeout=1)
            await asyncio.wait_for(reported.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(driver._write_scheduled_eod_report_if_due.call_count, 1)

        asyncio.run(exercise())

    def test_backtest_reports_at_simulated_close_without_a_bar(self):
        from MachineTrader.helpers.backtest_sim import SimBroker, SimClock
        from MachineTrader.strategies.master_backtest import MasterMomentumBacktestDriver

        ny = ZoneInfo("America/New_York")
        clock = SimClock()
        broker = SimBroker(clock)
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "backtest_eod.csv"
            driver = MasterMomentumBacktestDriver(
                ["SPY"], [lambda context: None],
                strategy_params={"eod_report_file": str(report), "log_dir_name": directory},
                sim_clock=clock, sim_broker=broker,
                bars_by_minute=[
                    (datetime(2026, 11, 27, 12, 0, tzinfo=ny), []),
                    (datetime(2026, 11, 27, 13, 10, tzinfo=ny), []),
                    (datetime(2026, 11, 30, 12, 0, tzinfo=ny), []),
                ],
            )
            driver._collect_submitted_orders_by_id = Mock(return_value={})
            driver._print_backtest_progress = Mock()
            asyncio.run(driver.run())
            with report.open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(
                [(row["symbol"], row["timestamp"]) for row in rows],
                [("SPY", "2026-11-27 13:05:00"), ("SPY", "2026-11-30 16:05:00")],
            )

    def test_cli_symbol_file_precedence_and_working_directory(self):
        from MachineTrader.helpers.parse_args import resolve_script_symbol, resolve_script_symbols

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_dir = root / "config"
            config_dir.mkdir()
            config = config_dir / "config.env"
            config.write_text("SYMBOL_FILE_NAME=config.csv\nSTRATEGY_SYMBOLS=IWM\n")
            (config_dir / "config.csv").write_text("symbol\nDIA\n")
            (root / "cli.csv").write_text("symbol\nQQQ\nSPY\n")
            cli_file = os.path.relpath(root / "cli.csv")
            self.assertEqual(resolve_script_symbols(["AAPL"], config, cli_symbol_file=cli_file), ["AAPL"])
            self.assertEqual(resolve_script_symbols([], config, cli_symbol_file=cli_file), ["QQQ", "SPY"])
            self.assertEqual(resolve_script_symbol(None, config, cli_symbol_file=cli_file), "QQQ")
            self.assertEqual(resolve_script_symbols([], config), ["DIA"])
            config.write_text("STRATEGY_SYMBOLS=IWM\n")
            self.assertEqual(resolve_script_symbols([], config), ["IWM"])

    def test_cli_symbol_file_errors_and_higher_priority_symbols(self):
        from MachineTrader.helpers.parse_args import resolve_script_symbols

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("STRATEGY_SYMBOLS=IWM\n")
            csv_file = Path(directory) / "missing.csv"
            self.assertEqual(resolve_script_symbols(["SPY"], config, cli_symbol_file=csv_file), ["SPY"])
            with self.assertRaises(FileNotFoundError):
                resolve_script_symbols([], config, cli_symbol_file=csv_file)
            csv_file.write_text("symbol\n")
            with self.assertRaisesRegex(ValueError, "No symbols"):
                resolve_script_symbols([], config, cli_symbol_file=csv_file)

    def test_cli_file_quantity_precedence(self):
        from MachineTrader.helpers.parse_args import resolve_script_quantities

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(
                "SYMBOL_FILE_NAME=config.csv\nSTRATEGY_SYMBOLS=SPY,QQQ,IWM,DIA\n"
                "STRATEGY_QUANTITY=9,8,7,6\n"
            )
            (root / "config.csv").write_text("symbol,qty\nSPY,5\nQQQ,4\nIWM,3\n")
            cli_file = root / "cli.csv"
            cli_file.write_text("symbol,qty\nSPY,2\nQQQ,1\nIWM,\nDIA,\n")
            quantities = resolve_script_quantities(
                ["SPY", "QQQ", "IWM", "DIA"], config,
                cli_symbol_file=cli_file, cli_quantities={"SPY": 10},
            )
            self.assertEqual(quantities, {"SPY": 10, "QQQ": 1, "IWM": 3, "DIA": 6})

    def test_symbol_precedence_and_relative_csv(self):
        from MachineTrader.helpers.parse_args import resolve_script_symbol, resolve_script_symbols

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            csv_file = Path(directory) / "symbols.csv"
            config.write_text("SYMBOL_FILE_NAME=symbols.csv\nSTRATEGY_SYMBOLS=IWM, DIA\n")
            csv_file.write_text("symbol,quantity\nspy,2\nQQQ,3\nSPY,4\n")
            self.assertEqual(resolve_script_symbols(["aapl", "msft"], config), ["AAPL", "MSFT"])
            self.assertEqual(resolve_script_symbols([], config), ["SPY", "QQQ"])
            self.assertEqual(resolve_script_symbol(None, config), "SPY")
            config.write_text("STRATEGY_SYMBOLS=iwm, DIA\n")
            self.assertEqual(resolve_script_symbols([], config), ["IWM", "DIA"])

    def test_missing_and_empty_symbol_files_are_errors_but_cli_wins(self):
        from MachineTrader.helpers.parse_args import resolve_script_symbols

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("SYMBOL_FILE_NAME=symbols.csv\nSTRATEGY_SYMBOLS=IWM\n")
            self.assertEqual(resolve_script_symbols(["SPY"], config), ["SPY"])
            with self.assertRaises(FileNotFoundError):
                resolve_script_symbols([], config)
            (Path(directory) / "symbols.csv").write_text("symbol\n")
            with self.assertRaisesRegex(ValueError, "No symbols"):
                resolve_script_symbols([], config)

    def test_quantity_precedence_and_invalid_values(self):
        from MachineTrader.helpers.parse_args import resolve_script_quantities

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            csv_file = Path(directory) / "symbols.csv"
            config.write_text(
                "SYMBOL_FILE_NAME=symbols.csv\nSTRATEGY_SYMBOLS=SPY,QQQ,IWM\n"
                "STRATEGY_QUANTITY=9,8,7\n"
            )
            csv_file.write_text("symbol,qty\nSPY,2\nQQQ,3\nIWM,\n")
            self.assertEqual(
                resolve_script_quantities(["SPY", "QQQ", "IWM"], config, cli_quantities={"SPY": 5}),
                {"SPY": 5, "QQQ": 3, "IWM": 7},
            )
            for value in ("0", "nan", "bad"):
                with self.subTest(value=value):
                    csv_file.write_text(f"symbol,qty\nSPY,{value}\n")
                    with self.assertRaises(ValueError):
                        resolve_script_quantities(["SPY"], config)

    def test_proxy_reloads_csv_and_respects_cli_symbols(self):
        from MachineTrader.helpers.live_data import reload_proxy_configuration, resolve_proxy_schedule_from_env

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            csv_file = Path(directory) / "symbols.csv"
            config.write_text("SYMBOL_FILE_NAME=symbols.csv\n")
            csv_file.write_text("symbol\nQQQ\n")
            values = {"SYMBOL_FILE_NAME": "symbols.csv"}
            data = {"SPY": 1, "QQQ": 2}
            flush = Mock()
            kwargs = dict(
                env_file_path=str(config), env_values=values, env_file_signature=None,
                symbols=["SPY"], schedule=resolve_proxy_schedule_from_env(values),
                flush_pending=flush, clear_idle=Mock(), market_data=(data,), print_fn=Mock(),
            )
            result = reload_proxy_configuration(cli_symbols=[], **kwargs)
            self.assertEqual(result.symbols, ["QQQ"])
            self.assertTrue(result.symbols_changed)
            self.assertEqual(data, {"QQQ": 2})
            flush.assert_called_once()
            result = reload_proxy_configuration(cli_symbols=["SPY"], **kwargs)
            self.assertEqual(result.symbols, ["SPY"])
            self.assertFalse(result.symbols_changed)

    def test_proxy_reloads_cli_csv_instead_of_config_csv(self):
        from MachineTrader.helpers.live_data import reload_proxy_configuration, resolve_proxy_schedule_from_env

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("SYMBOL_FILE_NAME=missing.csv\n")
            cli_file = Path(directory) / "cli.csv"
            cli_file.write_text("symbol\nQQQ\n")
            values = {"SYMBOL_FILE_NAME": "missing.csv"}
            kwargs = dict(
                env_file_path=str(config), env_values=values, env_file_signature=None,
                cli_symbols=[], cli_symbol_file=str(cli_file), symbols=["SPY"],
                schedule=resolve_proxy_schedule_from_env(values), flush_pending=Mock(),
                clear_idle=Mock(), market_data=({},), print_fn=Mock(),
            )
            result = reload_proxy_configuration(**kwargs)
            self.assertEqual(result.symbols, ["QQQ"])
            cli_file.write_text("symbol\nIWM\n")
            kwargs.update(symbols=result.symbols, env_file_signature=result.env_file_signature)
            self.assertEqual(reload_proxy_configuration(**kwargs).symbols, ["IWM"])

    def test_proxy_starts_with_cli_csv_instead_of_config_csv(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "live_data_proxy.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("SYMBOL_FILE_NAME=missing.csv\n")
            cli_file = Path(directory) / "cli.csv"
            cli_file.write_text("symbol\nQQQ\n")
            argv = [str(script), "--config_file", str(config), "--symbol-file-name", str(cli_file)]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.market_data.resolve_data_feed",
                          side_effect=RuntimeError("stop before proxy starts")), \
                    patch("builtins.print") as output, \
                    self.assertRaisesRegex(RuntimeError, "stop before proxy starts"):
                runpy.run_path(str(script), run_name="__main__")
            output.assert_any_call("Setting up proxy for: ['QQQ']")

    def test_market_liquidation_filters_configured_symbols_or_uses_all_positions(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "liquidate_positions_market.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            for setting, expected in (("STRATEGY_SYMBOLS=SPY,QQQ\n", ["SPY"]), ("", ["SPY", "IWM"])):
                with self.subTest(setting=setting):
                    config.write_text(setting)
                    client = Mock()
                    client.get_all_positions.side_effect = [
                        [types.SimpleNamespace(symbol="SPY"), types.SimpleNamespace(symbol="IWM")], []
                    ]
                    sdk = Mock()
                    sdk.get_trading_client.return_value = client
                    with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            patch("time.sleep"):
                        runpy.run_path(str(script), run_name="__main__")
                    self.assertEqual([call.args[0] for call in client.close_position.call_args_list], expected)

    def test_ohlc_legacy_and_config_option_accept_symbols(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_ohlc.py"
        parse = runpy.run_path(str(script))["parse_arguments"]
        for argv in (
            [str(script), "/tmp/config.env", "SPY", "QQQ"],
            [str(script), "--config_file", "/tmp/config.env", "SPY", "QQQ"],
        ):
            with self.subTest(argv=argv), patch("sys.argv", argv):
                args = parse()
                self.assertEqual(args.environment_file, Path("/tmp/config.env"))
                self.assertEqual(args.symbols, ["SPY", "QQQ"])
        with patch("sys.argv", [str(script), "--config_file", "/tmp/config.env",
                                "--symbol-file-name", "symbols.csv"]):
            args = parse()
            self.assertEqual(args.environment_file, Path("/tmp/config.env"))
            self.assertEqual(args.symbol_file_name, "symbols.csv")

    def test_ticker_list_uses_shared_selection(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_ticker_list.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("STRATEGY_SYMBOLS=SPY,QQQ\n")
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch("builtins.print") as output:
                runpy.run_path(str(script), run_name="__main__")
            output.assert_any_call("Count: ", 2)
            output.assert_any_call("SPY")
            output.assert_any_call("QQQ")

    def test_submit_order_uses_configured_first_symbol_and_csv_quantity(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                "SYMBOL_FILE_NAME=symbols.csv\nSTRATEGY_SYMBOLS=SPY,QQQ\n"
                "STRATEGY_QUANTITY=9,8\nALPACA_TRADE_KEY=key\nALPACA_TRADE_SECRET=secret\n"
            )
            (Path(directory) / "symbols.csv").write_text("symbol,quantity\nQQQ,3\nSPY,2\n")
            sdk = Mock()
            sdk.create_trade_clients.return_value = (Mock(), Mock())
            sdk.get_shares_to_trade.side_effect = RuntimeError("stop before order")
            argv = [str(script), "--config_file", str(config), "--order-type", "limit",
                    "--side", "buy", "--delta", "0.5"]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    self.assertRaisesRegex(RuntimeError, "stop before order"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(sdk.get_shares_to_trade.call_args.args[:2], ("QQQ", 3))

    def test_submit_order_uses_cli_csv_symbol_and_quantity(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(
                "SYMBOL_FILE_NAME=missing.csv\nSTRATEGY_SYMBOLS=SPY\nSTRATEGY_QUANTITY=9\n"
                "ALPACA_TRADE_KEY=key\nALPACA_TRADE_SECRET=secret\n"
            )
            cli_file = root / "cli.csv"
            cli_file.write_text("symbol,quantity\nQQQ,3\nSPY,2\n")
            sdk = Mock()
            sdk.create_trade_clients.return_value = (Mock(), Mock())
            sdk.get_shares_to_trade.side_effect = RuntimeError("stop before order")
            argv = [str(script), "--config_file", str(config), "--SYMBOL_FILE_NAME", str(cli_file),
                    "--order-type", "limit", "--side", "buy", "--delta", "0.5"]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    self.assertRaisesRegex(RuntimeError, "stop before order"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(sdk.get_shares_to_trade.call_args.args[:2], ("QQQ", 3))

    def test_submit_scripts_share_option_precedence_and_configured_quantity(self):
        from alpaca.trading.enums import OrderSide

        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                "STRATEGY_SYMBOLS=QQQ\nSTRATEGY_QUANTITY=3\nDATA_FEED=sip\n"
                "ALPACA_TRADE_KEY=key\nALPACA_TRADE_SECRET=secret\n"
            )
            for name in ("submit_order.py", "submit_callback.py"):
                with self.subTest(script=name):
                    sdk = Mock()
                    sdk.create_trade_clients.return_value = (Mock(), Mock())
                    sdk.get_position_and_available_shares.return_value = (None, 3, 0)
                    sdk.get_shares_to_trade.side_effect = RuntimeError("stop before order")
                    argv = [str(scripts / name), "--config_file", str(config), "--order-type", "limit",
                            "--side", "sell", "--delta", "0.5"]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                            self.assertRaisesRegex(RuntimeError, "stop before order"):
                        runpy.run_path(str(scripts / name), run_name="__main__")
                    sdk.get_shares_to_trade.assert_called_once_with("QQQ", 3, OrderSide.SELL)

    def test_hold_overnight_uses_configured_symbols_and_quantities(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "hold_overnight.py"
        parse = runpy.run_path(str(script))["parse_arguments"]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("STRATEGY_SYMBOLS=SPY,QQQ\nSTRATEGY_QUANTITY=1,-2\n")
            with patch("sys.argv", [str(script), "--config_file", str(config)]):
                self.assertEqual(parse().ticker_qty_pairs, [("SPY", 1), ("QQQ", -2)])
            cli_file = Path(directory) / "cli.csv"
            cli_file.write_text("symbol,qty\nIWM,4\n")
            with patch("sys.argv", [str(script), "--config_file", str(config),
                                    "--symbol-file-name", str(cli_file)]):
                self.assertEqual(parse().ticker_qty_pairs, [("IWM", 4)])


class ScriptTradeBlotterTests(unittest.TestCase):
    def test_concurrent_events_preserve_rows_and_fields(self):
        from MachineTrader.helpers.file_handlers import append_script_trade_blotter_row

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "blotter.csv"
            append_script_trade_blotter_row(path, {"symbol": "OLD"}, event_type="submission")

            def write(index):
                append_script_trade_blotter_row(
                    path, {"symbol": str(index), f"field_{index % 4}": index}, event_type="confirmation",
                )

            with ThreadPoolExecutor(max_workers=8) as executor:
                list(executor.map(write, range(80)))
            with path.open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual(len(rows), 81)
            self.assertEqual({row["symbol"] for row in rows}, {"OLD", *(str(i) for i in range(80))})
            for row in rows[1:]:
                index = int(row["symbol"])
                self.assertEqual(row[f"field_{index % 4}"], str(index))

    def test_cancel_scripts_append_cancellations_and_errors_to_same_blotter(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(f"LOG_DIR={root}\nSTRATEGY_SYMBOLS=SPY\n")
            for script_name, failure in (("cancel_orders_all.py", False), ("cancel_orders.py", True)):
                sdk = AlpacAPI(enable_rate_limiting=False)
                sdk.trading_client = Mock()
                sdk.create_trade_clients = Mock()
                order = types.SimpleNamespace(id="order-1")
                sdk.trading_client.get_orders.return_value = [order]
                sdk.trading_client.get_order_by_id.return_value = Mock(
                    model_dump=Mock(return_value={"id": "order-1", "symbol": "SPY", "status": "canceled"}),
                )
                if failure:
                    sdk.trading_client.cancel_order_by_id.side_effect = RuntimeError("cancel failed")
                with patch("sys.argv", [str(scripts / script_name), "--config_file", str(config)]), \
                        patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk):
                    runpy.run_path(str(scripts / script_name), run_name="__main__")
            files = list(root.glob("*.csv"))
            self.assertEqual(len(files), 1)
            self.assertRegex(files[0].name, r"^blotter_\d{8}\.csv$")
            with files[0].open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["event"] for row in rows], ["cancellation", "error"])
            self.assertEqual(rows[1]["error"], "cancel failed")

    def test_submit_order_appends_submit_confirmation_and_error(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_order.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(f"LOG_DIR={root}\nDATA_FEED=sip\n")
            sdk = Mock()
            use_real_script_blotter(sdk)
            client = Mock()
            sdk.create_trade_clients.return_value = (client, Mock())
            sdk.get_shares_to_trade.return_value = (1, 1)
            client.submit_order.return_value = Mock(
                id="order-1", model_dump=Mock(return_value={"id": "order-1", "symbol": "SPY"}),
            )
            argv = [str(script), "SPY", "market", "buy", "1", "0", "--config_file", str(config)]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch("MachineTrader.helpers.confirmation_stream.open_ready_confirmation_fanout",
                          fake_submit_fanout(client)):
                runpy.run_path(str(script), run_name="__main__")
                client.submit_order.side_effect = RuntimeError("rejected")
                with self.assertRaisesRegex(SystemExit, "Trade order submission failed"):
                    runpy.run_path(str(script), run_name="__main__")
            client.get_order_by_id.assert_not_called()
            files = list(root.glob("*.csv"))
            self.assertEqual(len(files), 1)
            with files[0].open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["event"] for row in rows], ["submission", "confirmation", "error"])
            self.assertIn("rejected", rows[-1]["error"])

    def test_sdk_submission_and_error_share_blotter(self):
        from alpaca.trading.enums import OrderSide
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(f"LOG_DIR={root}\n")
            sdk = AlpacAPI(enable_rate_limiting=False)
            sdk.configure_script_blotter(config)
            sdk.trading_client = Mock()
            order = Mock(id="order-1", symbol="SPY", type="limit", side="buy", qty="1")
            order.model_dump.return_value = {"id": "order-1", "symbol": "SPY"}
            sdk.trading_client.submit_order.side_effect = [order, RuntimeError("rejected")]
            with patch.object(sdk, "_is_market_open_now", return_value=False):
                self.assertIs(sdk.submit_order("SPY", 1, OrderSide.BUY, "limit", 10), order)
                self.assertIsNone(sdk.submit_order("SPY", 1, OrderSide.BUY, "limit", 10))
            with Path(sdk.script_blotter_path()).open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["event"] for row in rows], ["submission", "error"])
            self.assertEqual(rows[1]["message"], "rejected")

    def test_blotter_rotates_at_new_york_midnight(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\n")
            sdk = AlpacAPI(enable_rate_limiting=False)
            sdk.configure_script_blotter(config)
            with patch("MachineTrader.helpers.file_handlers.datetime") as clock:
                clock.now.side_effect = [datetime(2026, 12, 20, 23, 59), datetime(2026, 12, 21, 0, 0)]
                sdk.record_script_trade_event("submission", {"id": "order-1", "timestamp": "before"})
                sdk.record_script_trade_event("confirmation", {"id": "order-1", "timestamp": "after"})
            self.assertTrue((Path(directory) / "blotter_20261220.csv").is_file())
            self.assertTrue((Path(directory) / "blotter_20261221.csv").is_file())

    def test_blotter_failure_does_not_repeat_a_submitted_order(self):
        from alpaca.trading.enums import OrderSide
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        sdk = AlpacAPI(enable_rate_limiting=False)
        sdk.configure_script_blotter("config.env")
        sdk.trading_client = Mock()
        sdk.trading_client.submit_order.return_value = Mock(
            id="order-1", symbol="SPY", type="limit", side="buy", qty="1",
        )
        with patch.object(sdk, "_is_market_open_now", return_value=False), \
                patch.object(sdk, "record_script_trade_event", side_effect=OSError("disk full")), \
                self.assertRaisesRegex(OSError, "disk full"):
            sdk.submit_order("SPY", 1, OrderSide.BUY, "limit", 10)
        sdk.trading_client.submit_order.assert_called_once()

    def test_market_liquidation_appends_its_order(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        script = Path(__file__).resolve().parents[1] / "scripts" / "liquidate_positions_market.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(f"LOG_DIR={root}\nSTRATEGY_SYMBOLS=SPY\n")
            sdk = AlpacAPI(enable_rate_limiting=False)
            sdk.trading_client = Mock()
            sdk.create_trade_clients = Mock()
            sdk.trading_client.get_all_positions.side_effect = [[types.SimpleNamespace(symbol="SPY")], []]
            sdk.trading_client.close_position.return_value = Mock(
                model_dump=Mock(return_value={"id": "order-1", "symbol": "SPY"}),
            )
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), patch("time.sleep"):
                runpy.run_path(str(script), run_name="__main__")
            with Path(sdk.script_blotter_path()).open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([(row["event"], row["symbol"]) for row in rows], [("submission", "SPY")])

    def test_overnight_and_limit_liquidation_use_same_blotter(self):
        from MachineTrader.helpers.file_handlers import build_trade_blotter_owner, record_trade_submission

        script = Path(__file__).resolve().parents[1] / "scripts" / "hold_overnight.py"
        overnight = runpy.run_path(str(script))["_csv_log_row"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(f"LOG_DIR={root}\n")
            with patch.dict(overnight.__globals__, {"_ENV_FILE": str(config)}):
                overnight("BUY", "SPY", 1, "order-1", "new", event_type="submission")
                overnight("BUY", "SPY", 1, "order-1", "filled", fill_price=10)
            owner = build_trade_blotter_owner(
                strategy_name="momentum", log_dir_name=str(root), script_config_file=str(config),
            )
            record_trade_submission(
                owner, symbol="QQQ", side_text="sell", qty=1, order_type="limit",
                price=20, strategy_label="liquidate",
                broker_order={"id": "order-2", "symbol": "QQQ", "limit_price": 20},
            )
            files = list(root.glob("*.csv"))
            self.assertEqual(len(files), 1)
            self.assertRegex(files[0].name, r"^blotter_\d{8}\.csv$")
            with files[0].open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["event"] for row in rows], ["submission", "confirmation", "submit"])
            self.assertEqual(rows[-1]["symbol"], "QQQ")

    def test_submit_callback_logs_submission_and_stream_update(self):
        from alpaca.trading.enums import OrderSide, OrderStatus
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        script = Path(__file__).resolve().parents[1] / "scripts" / "submit_callback.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(f"LOG_DIR={root}\nDATA_FEED=sip\n")
            sdk = AlpacAPI(enable_rate_limiting=False)
            client, stream = Mock(), Mock()
            sdk.trading_client = client
            sdk.create_trade_clients = Mock(return_value=(client, stream))
            sdk.create_data_client = Mock()
            sdk.get_position_and_available_shares = Mock(return_value=(None, 1, 0))
            sdk.get_shares_to_trade = Mock(return_value=(1, 1))
            response = Mock(id="order-1", symbol="SPY", type="market", side=OrderSide.BUY, qty="1")
            response.model_dump.return_value = {"id": "order-1", "symbol": "SPY"}
            client.submit_order.return_value = response
            client.get_order_by_id.return_value = Mock(
                status=OrderStatus.NEW, model_dump=Mock(return_value={"id": "order-1", "status": "new"}),
            )
            argv = [str(script), "SPY", "market", "buy", "1", "0", "--config_file", str(config)]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch.object(sdk, "_is_market_open_now", return_value=False), patch("time.sleep"):
                namespace = runpy.run_path(str(script))
            event = Mock(order=types.SimpleNamespace(id="order-1"))
            event.model_dump.return_value = {
                "event": "fill", "order": {"id": "order-1", "symbol": "SPY"}, "filled_qty": "1",
            }
            event.order.id = "other"
            asyncio.run(namespace["handle_trade_update"](event))
            event.order.id = "order-1"
            asyncio.run(namespace["handle_trade_update"](event))
            with Path(sdk.script_blotter_path()).open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["event"] for row in rows], ["submission", "confirmation", "confirmation"])
            self.assertEqual(rows[-1]["broker_event"], "fill")

    def test_confirmation_example_logs_non_fill_and_fill_updates(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "stream_confirmations.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\n")
            sdk, stream = Mock(), Mock()
            sdk.get_confirm_stream.return_value = stream
            stream.stop_ws = AsyncMock()
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk):
                callback = runpy.run_path(str(script))["handle_trade_update"]
            callback.__globals__["response"] = types.SimpleNamespace(id="order-1")
            for name in ("new", "fill"):
                event = Mock(event=name, order=types.SimpleNamespace(id="order-1"))
                event.model_dump.return_value = {"event": name, "order": {"symbol": "SPY"}}
                asyncio.run(callback(event))
            files = list(Path(directory).glob("blotter_*.csv"))
            self.assertEqual(len(files), 1)
            with files[0].open(newline="") as handle:
                rows = list(csv.DictReader(handle))
            self.assertEqual([row["broker_event"] for row in rows], ["new", "fill"])
            stream.stop_ws.assert_awaited_once()


class GetOrdersTests(unittest.TestCase):
    def test_account_orders_use_config_credentials_and_ignore_config_symbols(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_orders.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(
                f"ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
                f"LOG_DIR={root}\nSTRATEGY_SYMBOLS=SPY\nSYMBOL_FILE_NAME=missing.csv\n"
            )
            orders = [
                Mock(id=i, client_order_id=f"client-{i}", submitted_at=datetime.now(timezone.utc),
                     type="market", side="buy", model_dump=Mock(return_value={"symbol": symbol}))
                for i, symbol in enumerate(("QQQ", "IWM", "DIA"))
            ]
            client = Mock()
            client.get_orders.return_value = orders
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch.dict("os.environ", {"ALPACA_TRADE_KEY": "stale", "ALPACA_TRADE_SECRET": "stale"}), \
                    patch("MachineTrader.helpers.broker_orders.TradingClient", return_value=client) as factory, \
                    patch("builtins.print") as printed:
                runpy.run_path(str(script), run_name="__main__")
            factory.assert_called_once_with("file-key", "file-secret")
            self.assertIsNone(client.get_orders.call_args.kwargs["filter"].symbols)
            files = list(root.glob("open_orders_*.csv"))
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_text().splitlines(), ["symbol", "QQQ", "IWM", "DIA"])
            self.assertIn(str(files[0]), printed.call_args_list[-1].args[0])

    def test_explicit_symbols_and_cli_csv_filter_orders(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_orders.py"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.env"
            config.write_text(
                f"ALPACA_TRADE_KEY=file-key\nALPACA_TRADE_SECRET=file-secret\n"
                f"LOG_DIR={root}\nSTRATEGY_SYMBOLS=SPY\n"
            )
            csv_file = root / "symbols.csv"
            csv_file.write_text("symbol\nQQQ\n")
            for arguments, expected in (([], ["QQQ"]), (["IWM"], ["IWM"])):
                with self.subTest(arguments=arguments):
                    client = Mock()
                    client.get_orders.return_value = []
                    argv = [str(script), *arguments, "--symbol-file-name", str(csv_file),
                            "--config_file", str(config)]
                    with patch("sys.argv", argv), \
                            patch("MachineTrader.helpers.broker_orders.TradingClient", return_value=client), \
                            patch("builtins.print") as printed:
                        runpy.run_path(str(script), run_name="__main__")
                    self.assertEqual(client.get_orders.call_args.kwargs["filter"].symbols, expected)
                    printed.assert_any_call(f"No open orders found for {expected[0]}.")

    def test_missing_config_credentials_do_not_use_environment(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "get_orders.py"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text("STRATEGY_SYMBOLS=SPY\n")
            with patch("sys.argv", [str(script), "--config_file", str(config)]), \
                    patch.dict("os.environ", {"ALPACA_TRADE_KEY": "stale", "ALPACA_TRADE_SECRET": "stale"}), \
                    patch("MachineTrader.helpers.broker_orders.TradingClient") as factory, \
                    self.assertRaisesRegex(ValueError, "must define ALPACA_TRADE_KEY"):
                runpy.run_path(str(script), run_name="__main__")
            factory.assert_not_called()

    def test_pagination_uses_order_cursor_and_rejects_duplicate_pages(self):
        from MachineTrader.helpers.broker_orders import get_all_open_orders

        first_page = [types.SimpleNamespace(id=i) for i in range(500)]
        older = [types.SimpleNamespace(id=i) for i in (500, 501)]
        client = Mock()
        client.get_orders.side_effect = [first_page, older]
        orders = get_all_open_orders(client, ["SPY"])
        self.assertEqual([order.id for order in orders], list(range(502)))
        request = client.get_orders.call_args.kwargs["filter"]
        self.assertEqual(request.symbols, ["SPY"])
        self.assertEqual(request.to_request_fields()["before_order_id"], "499")
        client.get_orders.side_effect = [first_page, first_page]
        with self.assertRaisesRegex(RuntimeError, "Unable to paginate"):
            get_all_open_orders(client)


class OptionChainExportTests(unittest.TestCase):
    @staticmethod
    def contract(symbol, side, strike=100, **overrides):
        from alpaca.trading.enums import ContractType, ExerciseStyle

        values = {
            "symbol": symbol, "type": ContractType(side), "strike_price": strike,
            "root_symbol": "USO", "size": "100", "multiplier": "100",
            "style": ExerciseStyle.AMERICAN, "deliverables": None,
            "open_interest": "50", "close_price": None, "close_price_date": None,
        }
        values.update(overrides)
        return types.SimpleNamespace(**values)

    @staticmethod
    def clients(contracts):
        trading = Mock()
        trading.get_option_contracts.return_value = types.SimpleNamespace(
            option_contracts=contracts, next_page_token=None,
        )
        trading.get_calendar.return_value = [
            types.SimpleNamespace(date=date(2026, 12, 24)),
            types.SimpleNamespace(date=date(2026, 12, 23)),
        ]
        data = Mock()
        data.get_option_chain.return_value = {}
        data.get_option_bars.return_value = types.SimpleNamespace(data={})
        return trading, data

    def test_contract_pagination_and_repeated_token(self):
        from MachineTrader.helpers.option_chain import get_option_contracts

        call = self.contract("USO-C", "call")
        put = self.contract("USO-P", "put")
        client = Mock()
        client.get_option_contracts.side_effect = [
            types.SimpleNamespace(option_contracts=[call], next_page_token="next"),
            types.SimpleNamespace(option_contracts=[put], next_page_token=None),
        ]
        self.assertEqual(get_option_contracts(client, "USO", date(2026, 12, 23)), [call, put])
        first, second = [entry.args[0] for entry in client.get_option_contracts.call_args_list]
        self.assertEqual(first.expiration_date, date(2026, 12, 23))
        self.assertEqual(first.expiration_date_lte, date(2026, 12, 23))
        self.assertEqual(first.expiration_date_gte, date(2026, 12, 23))
        self.assertTrue(first.show_deliverables)
        self.assertEqual(second.page_token, "next")
        client.get_option_contracts.side_effect = [
            types.SimpleNamespace(option_contracts=[], next_page_token="next"),
            types.SimpleNamespace(option_contracts=[], next_page_token="next"),
        ]
        with self.assertRaisesRegex(RuntimeError, "repeated"):
            get_option_contracts(client, "USO", date(2026, 12, 23))

    def test_table_pairs_contracts_preserves_missing_data_and_session_values(self):
        from MachineTrader.helpers.option_chain import get_option_chain_rows

        call = self.contract("USO-C", "call")
        second_call = self.contract("USO-C2", "call")
        put = self.contract("USO-P", "put", close_price="1.20", close_price_date=date(2026, 12, 23))
        adjusted = self.contract("USO1-C", "call", root_symbol="USO1", size="50")
        trading, data = self.clients([call, second_call, put, adjusted])
        data.get_option_chain.return_value = {
            "USO-C": types.SimpleNamespace(
                latest_trade=types.SimpleNamespace(price=1.35),
                latest_quote=types.SimpleNamespace(bid_price=1.3, ask_price=1.4),
                implied_volatility=0.5749, greeks=types.SimpleNamespace(delta=0.25),
            ),
            "USO-P": types.SimpleNamespace(
                latest_trade=types.SimpleNamespace(price=1.5),
                latest_quote=None, implied_volatility=None, greeks=None,
            ),
        }
        ny = ZoneInfo("America/New_York")
        data.get_option_bars.return_value.data = {
            "USO-C": [
                types.SimpleNamespace(timestamp=datetime(2026, 12, 23, tzinfo=ny), close=1.1, volume=8),
                types.SimpleNamespace(timestamp=datetime(2026, 12, 24, tzinfo=ny), close=1.35, volume=12),
            ],
            "USO1-C": [
                types.SimpleNamespace(timestamp=datetime(2026, 12, 23, tzinfo=ny), close=2, volume=99),
            ],
        }
        rows = get_option_chain_rows(trading, data, "USO", date(2026, 12, 30),
                                     now=datetime(2026, 12, 26, 12, tzinfo=ny))
        self.assertEqual(len(rows), 3)
        row, duplicate_strike_row, adjusted_row = rows
        self.assertEqual((row["Call Symbol"], row["Put Symbol"]), ("USO-C", "USO-P"))
        self.assertEqual(str(row["Call IV (%)"]), "57.4900")
        self.assertEqual(str(row["Call Chg"]), "0.25")
        self.assertEqual(str(row["Put Chg"]), "0.30")
        self.assertEqual(row["Call Vol"], 12)
        self.assertEqual((row["Call Bid"], row["Call Ask"]), (1.3, 1.4))
        self.assertIsNone(row["Put Bid"])
        self.assertEqual(duplicate_strike_row["Call Symbol"], "USO-C2")
        self.assertIsNone(duplicate_strike_row["Put Symbol"])
        self.assertEqual(adjusted_row["Call Symbol"], "USO1-C")
        self.assertIsNone(adjusted_row["Call Vol"])
        self.assertIsNone(adjusted_row["Put Symbol"])
        request = data.get_option_bars.call_args.args[0]
        self.assertEqual(request.start.date(), date(2026, 12, 23))
        self.assertEqual(data.get_option_chain.call_args.args[0].expiration_date, date(2026, 12, 30))

    def test_bar_requests_are_batched_and_stale_close_is_not_used(self):
        from MachineTrader.helpers.option_chain import get_option_chain_rows

        contracts = [
            self.contract(f"USO-C{i}", "call", strike=i, close_price="1.00",
                          close_price_date=date(2026, 12, 22))
            for i in range(101)
        ]
        trading, data = self.clients(contracts)
        data.get_option_chain.return_value = {
            "USO-C0": types.SimpleNamespace(
                latest_trade=types.SimpleNamespace(price=2), latest_quote=None,
                implied_volatility=None, greeks=None,
            ),
        }
        rows = get_option_chain_rows(trading, data, "USO", date(2026, 12, 30),
                                     now=datetime(2026, 12, 24, 18, tzinfo=timezone.utc))
        self.assertEqual(len(rows), 101)
        self.assertIsNone(rows[0]["Call Chg"])
        batches = [entry.args[0].symbol_or_symbols for entry in data.get_option_bars.call_args_list]
        self.assertEqual([len(batch) for batch in batches], [100, 1])

    def test_script_writes_csv_with_selected_credentials_and_fails_before_writing(self):
        from MachineTrader.helpers.option_chain import OPTION_CHAIN_COLUMNS

        script = Path(__file__).resolve().parents[1] / "scripts" / "get_live_options.py"
        trading, data = self.clients([self.contract("USO-C", "call")])
        today = datetime.now(ZoneInfo("America/New_York")).date()
        trading.get_calendar.return_value = [
            types.SimpleNamespace(date=today - timedelta(days=1)),
            types.SimpleNamespace(date=today),
        ]
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(
                f"ALPACA_TRADE_KEY=selected\nALPACA_TRADE_SECRET=secret\nLOG_DIR={directory}\n"
                "ALPACA_BASE_URL=https://example.test\n"
            )
            args = [str(script), "uso", "2026-12-30", "--config_file", str(config)]
            with patch("sys.argv", args), \
                    patch("MachineTrader.helpers.option_chain.TradingClient", return_value=trading) as trade_factory, \
                    patch("MachineTrader.helpers.option_chain.OptionHistoricalDataClient", return_value=data) as data_factory, \
                    patch.dict("os.environ", {"ALPACA_TRADE_KEY": "stale", "ALPACA_TRADE_SECRET": "stale"}), \
                    patch("builtins.print"):
                runpy.run_path(str(script), run_name="__main__")
            trade_factory.assert_called_once_with("selected", "secret", url_override="https://example.test")
            data_factory.assert_called_once_with("selected", "secret")
            files = list(Path(directory).glob("options_USO_2026-12-30_*.csv"))
            self.assertEqual(len(files), 1)
            with files[0].open(newline="") as stream:
                reader = csv.DictReader(stream)
                self.assertEqual(reader.fieldnames, list(OPTION_CHAIN_COLUMNS))
                rows = list(reader)
            self.assertEqual(rows[0]["Call Symbol"], "USO-C")
            self.assertEqual(rows[0]["Call Last"], "")
            data.get_option_bars.side_effect = RuntimeError("unavailable")
            with patch("sys.argv", args), \
                    patch("MachineTrader.helpers.option_chain.TradingClient", return_value=trading), \
                    patch("MachineTrader.helpers.option_chain.OptionHistoricalDataClient", return_value=data), \
                    self.assertRaisesRegex(SystemExit, "unavailable"):
                runpy.run_path(str(script), run_name="__main__")
            self.assertEqual(len(list(Path(directory).glob("options_*.csv"))), 1)


class OptionSubmissionTests(unittest.TestCase):
    @staticmethod
    def contract(symbol="SPY270115C00730000", *, option_type="call", tradable=True):
        from alpaca.trading.enums import ContractType

        return types.SimpleNamespace(
            symbol=symbol, underlying_symbol="SPY", expiration_date=date(2027, 1, 15),
            strike_price=730.0, type=ContractType(option_type), tradable=tradable,
        )

    def test_both_scripts_submit_option_intents_with_market_or_limit(self):
        from alpaca.trading.enums import PositionIntent, OrderSide, OrderType, TimeInForce

        scripts = Path(__file__).resolve().parents[1] / "scripts"
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.env"
            config.write_text(f"LOG_DIR={directory}\nDATA_FEED=invalid\n")
            for name in ("submit_order.py", "submit_callback.py"):
                for side, intent, option_type, price in (
                    ("buy", "buy_to_open", "call", None),
                    ("sell", "sell_to_close", "put", 1.25),
                    ("sell", "sell_to_open", "call", None),
                    ("buy", "buy_to_close", "put", 1.25),
                ):
                    with self.subTest(script=name, intent=intent):
                        contract_symbol = f"SPY270115{'C' if option_type == 'call' else 'P'}00730000"
                        sdk, client = Mock(), Mock()
                        use_real_script_blotter(sdk)
                        sdk.orders_list = {}
                        sdk.create_trade_clients.return_value = (client, Mock())
                        client.get_option_contracts.return_value = types.SimpleNamespace(
                            option_contracts=[self.contract(contract_symbol, option_type=option_type)],
                            next_page_token=None,
                        )
                        client.submit_order.return_value = Mock(
                            id="order-1", model_dump=Mock(return_value={"id": "order-1", "symbol": contract_symbol}),
                        )
                        client.get_order_by_id.return_value = Mock(
                            status=types.SimpleNamespace(value="new"),
                            model_dump=Mock(return_value={"id": "order-1", "symbol": contract_symbol, "status": "new"}),
                        )
                        argv = [
                            str(scripts / name), "SPY", "--order-type", "option", "--side", side,
                            "--shares", "2", "--option-type", option_type, "--strike", "730.00",
                            "--expiration", "2027-01-15", "--position-intent", intent,
                            "--config_file", str(config),
                        ]
                        if price is not None:
                            argv.extend(["--price", str(price)])
                        with patch("sys.argv", argv), \
                                patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                                patch("MachineTrader.helpers.confirmation_stream.open_ready_confirmation_fanout",
                                      fake_submit_fanout(client)), \
                                patch("builtins.input", side_effect=AssertionError("unexpected prompt")), \
                                patch("time.sleep"), patch("builtins.print"):
                            namespace = runpy.run_path(
                                str(scripts / name), run_name="__main__" if name == "submit_order.py" else None,
                            )
                        if name == "submit_callback.py":
                            event = Mock(order=types.SimpleNamespace(id="order-1"))
                            event.model_dump.return_value = {
                                "event": "fill", "order": {"id": "order-1", "symbol": contract_symbol},
                            }
                            asyncio.run(namespace["handle_trade_update"](event))
                        with next(Path(directory).glob("blotter_*.csv")).open(newline="") as stream:
                            blotter = list(csv.DictReader(stream))
                        self.assertEqual(blotter[-1]["event"], "confirmation")
                        self.assertEqual(blotter[-1]["broker_event"], "fill")
                        self.assertEqual(blotter[-1]["symbol"], contract_symbol)
                        request = client.submit_order.call_args.kwargs["order_data"]
                        self.assertEqual(request.symbol, contract_symbol)
                        self.assertEqual(request.qty, 2)
                        self.assertEqual(request.side, OrderSide(side))
                        self.assertEqual(request.position_intent, PositionIntent(intent))
                        self.assertEqual(request.time_in_force, TimeInForce.DAY)
                        self.assertTrue(request.client_order_id)
                        self.assertEqual(request.type, OrderType.LIMIT if price is not None else OrderType.MARKET)
                        if price is not None:
                            self.assertEqual(request.limit_price, price)
                            self.assertFalse(request.extended_hours)
                        else:
                            self.assertIsNone(request.extended_hours)
                        sdk.create_data_client.assert_not_called()
                        sdk.get_shares_to_trade.assert_not_called()
                        sdk.get_position_and_available_shares.assert_not_called()
                        sdk.submit_order.assert_not_called()
                        client.submit_order.assert_called_once()
                        if name == "submit_order.py":
                            client.get_order_by_id.assert_not_called()

    def test_invalid_option_arguments_fail_before_clients(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        common = [
            "SPY", "--order-type", "option", "--side", "buy", "--shares", "1",
            "--option-type", "call", "--strike", "730", "--expiration", "2027-01-15",
            "--position-intent", "buy_to_open",
        ]
        changes = (
            (["--shares", "0.5"], "whole number"),
            (["--shares", "nan"], "whole number"),
            (["--position-intent", "sell_to_open"], "must match"),
            (["--delta", "0.5"], "not used"),
        )
        for name in ("submit_order.py", "submit_callback.py"):
            for extra, message in changes:
                with self.subTest(script=name, extra=extra), \
                        patch("sys.argv", [str(scripts / name), *common, *extra]), \
                        patch("MachineTrader.helpers.alpacasdk.AlpacAPI") as sdk, \
                        self.assertRaisesRegex(ValueError, message):
                    runpy.run_path(str(scripts / name), run_name="__main__")
                sdk.assert_not_called()
            without_qty = common.copy()
            without_qty.remove("--shares")
            without_qty.remove("1")
            with patch("sys.argv", [str(scripts / name), *without_qty]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI") as sdk, \
                    self.assertRaisesRegex(ValueError, "explicit positive whole"):
                runpy.run_path(str(scripts / name), run_name="__main__")
            sdk.assert_not_called()
            without_intent = common[:-2]
            with patch("sys.argv", [str(scripts / name), *without_intent]), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI") as sdk, \
                    self.assertRaisesRegex(ValueError, "require --option-type"):
                runpy.run_path(str(scripts / name), run_name="__main__")
            sdk.assert_not_called()
            for flag, value in (("--strike", "nan"), ("--expiration", "20270115")):
                with patch("sys.argv", [str(scripts / name), *common, flag, value]), \
                        patch("sys.stderr"), patch("MachineTrader.helpers.alpacasdk.AlpacAPI") as sdk, \
                        self.assertRaises(SystemExit):
                    runpy.run_path(str(scripts / name), run_name="__main__")
                sdk.assert_not_called()

    def test_positional_option_type_and_option_arguments_on_stock(self):
        from MachineTrader.helpers.parse_args import add_submit_order_arguments, resolve_submit_order_inputs

        parser = argparse.ArgumentParser()
        add_submit_order_arguments(parser, adjustment_name="delta")
        args = parser.parse_args([
            "SPY", "option", "buy", "1", "--option-type", "put", "--strike", "730",
            "--expiration", "2027-01-15", "--position-intent", "buy_to_open", "--price", "1.5",
        ])
        self.assertEqual(resolve_submit_order_inputs(args, adjustment_name="delta")[:4],
                         ("SPY", "option", "buy", 1))
        args = parser.parse_args(["SPY", "--price", "1.5", "--strike", "730"])
        with self.assertRaisesRegex(ValueError, "require --order-type option"):
            resolve_submit_order_inputs(args, adjustment_name="delta")

    def test_ambiguous_contract_never_submits(self):
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        for name in ("submit_order.py", "submit_callback.py"):
            client, sdk = Mock(), Mock()
            sdk.create_trade_clients.return_value = (client, Mock())
            client.get_option_contracts.return_value = types.SimpleNamespace(
                option_contracts=[self.contract(), self.contract("SPY1270115C00730000")],
                next_page_token=None,
            )
            argv = [
                str(scripts / name), "SPY", "--order-type", "option", "--side", "sell",
                "--shares", "1", "--option-type", "call", "--strike", "730",
                "--expiration", "2027-01-15", "--position-intent", "sell_to_open",
            ]
            with patch("sys.argv", argv), \
                    patch("MachineTrader.helpers.alpacasdk.AlpacAPI", return_value=sdk), \
                    patch("builtins.print"), self.assertRaisesRegex(ValueError, "--option-symbol"):
                runpy.run_path(str(scripts / name), run_name="__main__")
            client.submit_order.assert_not_called()

    def test_contract_matching_requires_exact_unambiguous_tradable_contract(self):
        from decimal import Decimal
        from MachineTrader.helpers.broker_orders import resolve_option_order_contract

        client = Mock()
        standard = self.contract()
        adjusted = self.contract("SPY1270115C00730000")
        client.get_option_contracts.return_value = types.SimpleNamespace(
            option_contracts=[standard, adjusted], next_page_token=None,
        )
        params = (client, "SPY", date(2027, 1, 15), Decimal("730.00"), "call")
        with self.assertRaisesRegex(ValueError, "--option-symbol"):
            resolve_option_order_contract(*params)
        self.assertIs(resolve_option_order_contract(*params, option_symbol=adjusted.symbol), adjusted)
        with self.assertRaisesRegex(ValueError, "No matching"):
            resolve_option_order_contract(*params, option_symbol="OTHER")
        adjusted.tradable = False
        with self.assertRaisesRegex(ValueError, "not tradable"):
            resolve_option_order_contract(*params, option_symbol=adjusted.symbol)

    def test_callback_option_failure_is_recorded_and_not_retried(self):
        from alpaca.trading.enums import OrderSide, PositionIntent
        from MachineTrader.helpers.broker_orders import build_submit_order_request, submit_option_order_once

        request = build_submit_order_request(
            "SPY270115C00730000", 1, OrderSide.SELL, "market",
            position_intent=PositionIntent.SELL_TO_OPEN, client_order_id="test-id",
        )
        client, record = Mock(), Mock()
        client.submit_order.side_effect = RuntimeError("connection lost")
        with self.assertRaisesRegex(RuntimeError, "verify client_order_id test-id"):
            submit_option_order_once(client, request, record_event=record)
        client.submit_order.assert_called_once()
        self.assertEqual(record.call_args.args[0], "error")


class StrategyProxyReconnectTests(unittest.TestCase):
    def test_driver_waits_one_minute_after_proxy_error_or_clean_close(self):
        from MachineTrader.helpers import master_driver_core

        for clean_close in (False, True):
            with self.subTest(clean_close=clean_close):
                driver = object.__new__(master_driver_core.MasterDriver)
                driver.preflight_confirmation_fanout = AsyncMock(return_value=True)
                driver.preflight_proxy = AsyncMock()
                driver._confirmation_listener_loop = AsyncMock()
                driver._heartbeat_loop = AsyncMock()
                driver._proxy_ws_connect_kwargs = Mock(return_value={})
                driver.strategy_params = {}
                driver.data_proxy_url = "ws://localhost:8765"
                driver.confirmation_proxy_url = "ws://localhost:8766"
                driver.symbols = ["SPY"]
                driver._minute_process_chain_task = None

                connection = MagicMock()
                if clean_close:
                    socket = MagicMock()
                    socket.__aiter__.return_value = []
                    connection.__aenter__ = AsyncMock(return_value=socket)
                else:
                    connection.__aenter__ = AsyncMock(side_effect=OSError("proxy unavailable"))
                connection.__aexit__ = AsyncMock(return_value=False)
                with patch.object(master_driver_core.websockets, "connect", return_value=connection) as connect, \
                        patch.object(master_driver_core.asyncio, "sleep", new_callable=AsyncMock,
                                     side_effect=asyncio.CancelledError) as sleep, \
                        patch.object(master_driver_core, "print") as printed:
                    with self.assertRaises(asyncio.CancelledError):
                        asyncio.run(driver._run_live_stream())
                connect.assert_called_once()
                sleep.assert_awaited_once_with(60)
                self.assertIsNone(driver._proxy_stream_connected_at)
                self.assertTrue(any("Reconnecting in 60s" in str(call) for call in printed.call_args_list))

    def test_standalone_sdk_waits_one_minute_before_proxy_retry_and_preserves_fallback(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        sdk = types.SimpleNamespace(proxy_connected=False, run_direct_stream=AsyncMock())
        on_fallback = Mock()
        with patch("websockets.connect", side_effect=OSError("proxy unavailable")) as connect, \
                patch("asyncio.sleep", new_callable=AsyncMock) as sleep, \
                patch("builtins.print"):
            asyncio.run(AlpacAPI.connect_proxy_stream(
                sdk, "SPY", AsyncMock(), data_proxy_url="ws://localhost:8765",
                on_fallback_direct=on_fallback,
            ))
        self.assertEqual(connect.call_count, 3)
        self.assertEqual(sleep.await_args_list, [unittest.mock.call(60)] * 2)
        self.assertFalse(sdk.proxy_connected)
        on_fallback.assert_called_once_with()
        sdk.run_direct_stream.assert_awaited_once()

    def test_standalone_sdk_waits_after_clean_proxy_close(self):
        from MachineTrader.helpers.alpacasdk import AlpacAPI

        sdk = types.SimpleNamespace(proxy_connected=False, run_direct_stream=AsyncMock())
        socket = MagicMock()
        socket.__aiter__.return_value = []
        connection = MagicMock()
        connection.__aenter__ = AsyncMock(return_value=socket)
        connection.__aexit__ = AsyncMock(return_value=False)
        with patch("websockets.connect", return_value=connection), \
                patch("asyncio.sleep", new_callable=AsyncMock, side_effect=asyncio.CancelledError) as sleep, \
                patch("builtins.print"):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(AlpacAPI.connect_proxy_stream(sdk, "SPY", AsyncMock()))
        sleep.assert_awaited_once_with(60)
        self.assertFalse(sdk.proxy_connected)
        sdk.run_direct_stream.assert_not_awaited()


class StrategyIndicatorCsvTests(unittest.TestCase):
    def test_combines_metrics_and_appends_when_symbols_or_day_change(self):
        from MachineTrader.helpers.file_handlers import append_strategy_symbol_indicator_csvs

        with tempfile.TemporaryDirectory() as directory:
            owner = types.SimpleNamespace(strategy_params={"strategy_name": "Ratchet", "log_dir_name": directory})
            path = append_strategy_symbol_indicator_csvs(
                owner,
                minute_bars={"SPY": {"t": "2026-12-22T15:00:00Z"}},
                zscores_by_symbol={"SPY": 1.25, "QQQ": None},
                ema_by_symbol={"SPY": 100.5, "QQQ": None},
                volatility_by_symbol={"SPY": 0.125, "QQQ": None},
                symbol_order=["SPY", "QQQ"],
            )
            self.assertEqual(Path(path), Path(directory) / "Ratchet_ema.csv")
            self.assertEqual(
                append_strategy_symbol_indicator_csvs(
                    owner,
                    minute_bars={"IWM": {"t": "2026-12-23T15:00:00Z"}},
                    zscores_by_symbol={"IWM": -2.0},
                    ema_by_symbol={"IWM": 200.0},
                ),
                path,
            )
            with open(path, newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, ["timestamp", "symbol", "zscore", "ema", "volatility"])
                rows = list(reader)
            self.assertEqual(rows, [
                {"timestamp": "2026-12-22 10:00:00", "symbol": "QQQ", "zscore": "NA", "ema": "NA", "volatility": "NA"},
                {"timestamp": "2026-12-22 10:00:00", "symbol": "SPY", "zscore": "1.250000", "ema": "100.500000", "volatility": "0.125000"},
                {"timestamp": "2026-12-23 10:00:00", "symbol": "IWM", "zscore": "-2.000000", "ema": "200.000000", "volatility": "NA"},
            ])
            self.assertEqual(list(Path(directory).iterdir()), [Path(path)])

    def test_disabled_or_missing_timestamp_does_not_create_file(self):
        from MachineTrader.helpers.file_handlers import append_strategy_symbol_indicator_csvs

        with tempfile.TemporaryDirectory() as directory:
            owner = types.SimpleNamespace(strategy_params={
                "strategy_name": "Ratchet", "log_dir_name": directory, "disable_live_reporting": True,
            })
            self.assertEqual(append_strategy_symbol_indicator_csvs(
                owner, minute_bars={"SPY": {"t": "2026-12-22T15:00:00Z"}},
                zscores_by_symbol={"SPY": 1.0},
            ), "")
            owner.strategy_params["disable_live_reporting"] = False
            self.assertEqual(append_strategy_symbol_indicator_csvs(
                owner, minute_bars={"SPY": {"t": "invalid"}}, zscores_by_symbol={"SPY": 1.0},
            ), "")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_incompatible_existing_file_is_not_overwritten(self):
        from MachineTrader.helpers.file_handlers import append_strategy_symbol_indicator_csvs

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Ratchet_ema.csv"
            original = "timestamp,SPY\n2026-12-22 10:00:00,100\n"
            path.write_text(original, encoding="utf-8")
            owner = types.SimpleNamespace(strategy_params={"strategy_name": "Ratchet", "log_dir_name": directory})
            with self.assertRaisesRegex(ValueError, "Incompatible indicator CSV header"):
                append_strategy_symbol_indicator_csvs(
                    owner, minute_bars={"SPY": {"t": "2026-12-22T15:00:00Z"}},
                    zscores_by_symbol={"SPY": 1.0},
                )
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_ratchet_callback_writes_combined_indicators(self):
        from MachineTrader.strategies import strat_ratchet_single

        with tempfile.TemporaryDirectory() as directory:
            context = types.SimpleNamespace(
                strategy_params={"strategy_name": "Ratchet", "log_dir_name": directory, "strategy_symbols": ["SPY"]},
                minute_bars={"SPY": {"t": "2026-12-22T15:00:00Z", "c": 100.0}},
            )
            state = Mock()
            state.indicators = {"zscore": 1.25, "ema": 99.5, "volatility": 0.75}
            with patch.dict(strat_ratchet_single._STATE_BY_SYMBOL, {"SPY": state}, clear=True):
                strat_ratchet_single.call_back(context)
            state.on_minute.assert_called_once_with(context)
            with (Path(directory) / "Ratchet_ema.csv").open(newline="", encoding="utf-8") as handle:
                self.assertEqual(list(csv.DictReader(handle)), [{
                    "timestamp": "2026-12-22 10:00:00", "symbol": "SPY",
                    "zscore": "1.250000", "ema": "99.500000", "volatility": "0.750000",
                }])


class RatchetHeartbeatTests(unittest.TestCase):
    def make_driver(self, strategy_function):
        from MachineTrader.helpers.master_driver_core import MasterDriver

        driver = object.__new__(MasterDriver)
        driver.strategy_functions = [strategy_function]
        driver.symbols = ["SPY"]
        driver.required_symbols = {"SPY"}
        driver.latest_symbol_prices = {"SPY": 100.0}
        driver.latest_symbol_timestamps = {}
        driver.trading_client = None
        driver._last_heartbeat_emitted_at = None
        driver._local_realized_pnl_by_symbol = {}
        driver._processing_minute_key = None
        driver._reload_strategy_params_from_env = Mock()
        driver._recent_broker_response_messages_text = Mock(return_value="none")
        driver._append_message_csv = Mock()
        driver._persist_position_queue_file = Mock()
        driver._extract_symbol_indicators = Mock(return_value={
            "zscore": 1.25,
            "ema": 99.5,
            "volatility": 0.75,
        })
        return driver

    def emit_heartbeat(self, driver):
        from MachineTrader.helpers import master_driver_core

        with patch.object(
            master_driver_core._reporting_helpers,
            "compute_symbol_pnl_maps",
            return_value=({}, {}, {}, 0.0, 0.0),
        ), patch("builtins.print") as printed:
            driver._emit_heartbeat(
                minute_text="2026-12-23 10:00:00",
                merged_local_queue={},
                unrealized_by_symbol={},
                realized_local_num=0.0,
                emit_none_price=False,
            )
        heartbeat_call = next(call for call in printed.call_args_list if call.args and call.args[0] == "💓 ")
        return heartbeat_call.args[1], driver._append_message_csv.call_args.args[1]

    def test_ratchet_heartbeat_includes_latest_indicators_in_print_and_csv(self):
        from MachineTrader.strategies import strat_ratchet_single
        from MachineTrader.helpers.master_driver_core import MasterDriver

        driver = self.make_driver(strat_ratchet_single.call_back)
        driver._extract_symbol_indicators = MasterDriver._extract_symbol_indicators.__get__(driver)
        driver.latest_execution_hints = {
            "SPY": {"zscore": -1.0, "ema": 90.0, "volatility": 10.0},
        }
        with patch.dict(
            strat_ratchet_single._STATE_BY_SYMBOL,
            {"SPY": types.SimpleNamespace(indicators={"zscore": 1.25, "ema": 99.5, "volatility": 0.75})},
        ):
            message, row = self.emit_heartbeat(driver)
        for key, printed_value, csv_value in (
            ("zscore", "1.25", "1.250000"),
            ("price_ema", "99.50", "99.500000"),
            ("return_vol", "0.75", "0.750000"),
        ):
            with self.subTest(key=key):
                self.assertIn(f"{key}={printed_value}", message)
                self.assertEqual(row[key], csv_value)

    def test_other_strategy_heartbeat_format_is_unchanged(self):
        driver = self.make_driver(lambda context: None)
        message, row = self.emit_heartbeat(driver)
        self.assertNotIn("zscore=", message)
        self.assertNotIn("price_ema=", message)
        self.assertNotIn("return_vol=", message)
        self.assertNotIn("zscore", row)
        driver._extract_symbol_indicators.assert_not_called()


if __name__ == "__main__":
    unittest.main()
