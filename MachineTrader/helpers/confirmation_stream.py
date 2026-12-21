from __future__ import annotations

import asyncio
import errno
import inspect
import json
import os
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import urlparse

import websockets
from alpaca.trading.client import TradingClient
from alpaca.trading.requests import OrderRequest

from MachineTrader.helpers.alpacasdk import AlpacAPI
from MachineTrader.helpers.api_responses import is_terminal_order_status, normalize_broker_event_name
from MachineTrader.helpers.args import FALLBACK_CONFIRMATION_PROXY_URL, resolve_confirmation_proxy_url
from MachineTrader.helpers.file_handlers import NY_TZ
from MachineTrader.helpers.utils import convert_to_nytzone


DEFAULT_CONFIRMATION_PROXY_URL = resolve_confirmation_proxy_url()


def _optional_float_env(name: str, default: float | None) -> float | None:
    raw_value = str(os.getenv(name, "")).strip()
    if not raw_value:
        return default

    lowered = raw_value.lower()
    if lowered in {"none", "off", "false", "disable", "disabled"}:
        return None

    try:
        parsed = float(raw_value)
    except ValueError:
        return default

    if parsed <= 0.0:
        return None
    return parsed


def parse_confirmation_proxy_url(url: str | None) -> tuple[str, int, str]:
    raw_url = str(url or DEFAULT_CONFIRMATION_PROXY_URL).strip() or DEFAULT_CONFIRMATION_PROXY_URL
    parsed = urlparse(raw_url)
    host = str(parsed.hostname or "127.0.0.1").strip() or "127.0.0.1"
    port = int(parsed.port or 8766)
    path = str(parsed.path or "").strip() or "/"
    return host, port, path


def normalize_trade_update_event(event_data: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {}

    if isinstance(event_data, dict):
        payload = dict(event_data)
    else:
        for method_name in ("model_dump", "dict"):
            method = getattr(event_data, method_name, None)
            if not callable(method):
                continue
            try:
                candidate = method()
            except TypeError:
                try:
                    candidate = method(mode="python")
                except Exception:
                    candidate = None
            except Exception:
                candidate = None
            if isinstance(candidate, dict):
                payload = dict(candidate)
                break

    order_payload = payload.get("order") if isinstance(payload.get("order"), dict) else {}
    normalized = dict(order_payload)
    normalized["event"] = str(payload.get("event", normalized.get("event", "")) or "").strip()
    normalized["event_id"] = str(payload.get("event_id", "") or "").strip()
    normalized["execution_id"] = str(payload.get("execution_id", "") or "").strip()
    normalized["timestamp"] = payload.get("timestamp", normalized.get("timestamp"))
    normalized["position_qty"] = payload.get("position_qty", normalized.get("position_qty"))
    normalized["event_qty"] = payload.get("qty", None)
    normalized["event_price"] = payload.get("price", None)

    status_text = str(normalized.get("status", "") or "").strip()
    if not status_text:
        normalized["status"] = str(payload.get("event", "") or "").strip()

    if "id" not in normalized:
        normalized_order_id = (
            payload.get("id")
            or payload.get("order_id")
            or payload.get("client_order_id")
        )
        if normalized_order_id is not None:
            normalized["id"] = normalized_order_id

    return normalized


class ConfirmationStreamOwner:
    def __init__(
        self,
        *,
        env_file: str | None = None,
        listen_url: str | None = None,
        ping_interval: float | None = None,
        ping_timeout: float | None = None,
        close_timeout: float = 20.0,
    ):
        self.env_file = env_file
        self.listen_url = resolve_confirmation_proxy_url(env_file=env_file, explicit_url=listen_url)
        self.ping_interval = _optional_float_env(
            "CONFIRMATION_FANOUT_PING_INTERVAL",
            ping_interval,
        )
        self.ping_timeout = _optional_float_env(
            "CONFIRMATION_FANOUT_PING_TIMEOUT",
            ping_timeout,
        )
        close_timeout_value = _optional_float_env("CONFIRMATION_FANOUT_CLOSE_TIMEOUT", close_timeout)
        self.close_timeout = float(close_timeout if close_timeout_value is None else close_timeout_value)
        self.idle_shutdown_seconds = _optional_float_env(
            "CONFIRMATION_OWNER_IDLE_SHUTDOWN_SECONDS",
            24.0 * 3600.0,
        )
        self.alpaca_api = AlpacAPI()
        self._clients: set[Any] = set()
        self._last_confirm_at = time.monotonic()
        self._upstream_ready = asyncio.Event()

    async def _handle_driver_client(self, websocket):
        ready = asyncio.create_task(self._upstream_ready.wait())
        closed = asyncio.create_task(websocket.wait_closed())
        try:
            done, _ = await asyncio.wait({ready, closed}, return_when=asyncio.FIRST_COMPLETED)
            if closed in done:
                return
        finally:
            for task in (ready, closed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(ready, closed, return_exceptions=True)
        if not self._upstream_ready.is_set():
            await websocket.close(code=1011, reason="Alpaca confirmation stream disconnected")
            return
        self._clients.add(websocket)
        try:
            await websocket.send(json.dumps({
                "type": "hello", "channel": "trade_updates", "upstream_ready": True,
            }, ensure_ascii=True))
            await websocket.wait_closed()
        finally:
            self._clients.discard(websocket)

    def _track_upstream(self, confirm_stream):
        dispatch = confirm_stream._dispatch
        close = confirm_stream.close

        async def tracked_dispatch(message):
            data = message.get("data")
            if (
                message.get("stream") == "listening"
                and isinstance(data, dict)
                and "trade_updates" in data.get("streams", [])
            ):
                self._upstream_ready.set()
            await dispatch(message)

        async def tracked_close():
            self._upstream_ready.clear()
            for websocket in tuple(self._clients):
                await websocket.close(code=1011, reason="Alpaca confirmation stream disconnected")
            await close()

        confirm_stream._dispatch = tracked_dispatch
        confirm_stream.close = tracked_close

    async def _broadcast_payload(self, payload: dict[str, Any]):
        if not self._clients:
            return

        message = json.dumps(payload, default=str, ensure_ascii=True)
        stale_clients: list[Any] = []
        for websocket in tuple(self._clients):
            try:
                await websocket.send(message)
            except Exception:
                stale_clients.append(websocket)

        for websocket in stale_clients:
            self._clients.discard(websocket)

    async def _handle_trade_update(self, event_data):
        self._last_confirm_at = time.monotonic()
        payload = normalize_trade_update_event(event_data)
        if not payload:
            return
        await self._broadcast_payload(payload)

    async def _idle_shutdown_watchdog(self):
        idle_limit = self.idle_shutdown_seconds
        if idle_limit is None:
            return

        check_interval = min(idle_limit, 60.0)
        while True:
            await asyncio.sleep(check_interval)
            idle_seconds = time.monotonic() - self._last_confirm_at
            if idle_seconds >= idle_limit:
                print(
                    "🛑 ",
                    f"No confirmations received in {idle_seconds / 3600.0:.1f}h; shutting down idle confirmation stream owner.",
                )
                return

    async def run(self):
        host, port, path = parse_confirmation_proxy_url(self.listen_url)
        bind_url = f"ws://{host}:{port}{path if path != '/' else ''}"

        # Bind before touching Alpaca so an already-running owner is a no-op, not a crash.
        try:
            server = await websockets.serve(
                self._handle_driver_client,
                host,
                port,
                ping_interval=self.ping_interval,
                ping_timeout=self.ping_timeout,
                close_timeout=self.close_timeout,
            )
        except OSError as exc:
            if exc.errno == errno.EADDRINUSE:
                print(
                    "ℹ️ ",
                    f"Confirmation stream owner already running on {bind_url}; not starting a duplicate.",
                )
                return
            raise

        self.alpaca_api.create_trade_clients(env_file=self.env_file)
        confirm_stream = self.alpaca_api.get_confirm_stream()
        confirm_stream.subscribe_trade_updates(self._handle_trade_update)
        self._track_upstream(confirm_stream)

        print("✅ ", f"Confirmation stream owner listening on {bind_url}")
        self._last_confirm_at = time.monotonic()

        async with server:
            stream_task = asyncio.ensure_future(confirm_stream._run_forever())
            idle_task = asyncio.ensure_future(self._idle_shutdown_watchdog())
            done, pending = await asyncio.wait({stream_task, idle_task}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in pending:
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            for task in done:
                exc = task.exception()
                if exc is not None:
                    raise exc

    async def close(self):
        await self.alpaca_api.cleanup_websocket()


async def consume_confirmation_fanout(
    url: str,
    on_payload: Callable[[dict[str, Any]], Awaitable[None] | None],
    *,
    reconnect_delay: float = 5.0,
    open_timeout: float = 10.0,
    close_timeout: float = 20.0,
    ping_interval: float | None = None,
    ping_timeout: float | None = None,
    print_fn=print,
    env_file: str | None = None,
    respawn_after_failures: int = 3,
    respawn_cooldown: float = 30.0,
):
    ws_ping_interval = _optional_float_env("CONFIRMATION_FANOUT_CLIENT_PING_INTERVAL", ping_interval)
    ws_ping_timeout = _optional_float_env("CONFIRMATION_FANOUT_CLIENT_PING_TIMEOUT", ping_timeout)
    ws_close_timeout = _optional_float_env("CONFIRMATION_FANOUT_CLIENT_CLOSE_TIMEOUT", close_timeout)
    resolved_close_timeout = float(close_timeout if ws_close_timeout is None else ws_close_timeout)

    consecutive_failures = 0
    last_respawn_at: float | None = None

    while True:
        try:
            async with websockets.connect(
                url,
                open_timeout=float(open_timeout),
                close_timeout=resolved_close_timeout,
                ping_interval=ws_ping_interval,
                ping_timeout=ws_ping_timeout,
            ) as websocket:
                print_fn("🔌 ", f"Connected to confirmation fanout {url}")
                consecutive_failures = 0
                async for message in websocket:
                    payload = json.loads(message)
                    if isinstance(payload, dict) and str(payload.get("type", "")).strip().lower() == "hello":
                        continue
                    result = on_payload(payload)
                    if inspect.isawaitable(result):
                        await result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            consecutive_failures += 1
            print_fn("🔄 ", f"Confirmation fanout error: {exc}. Reconnecting in {float(reconnect_delay):.1f}s...")

            # The shared owner can idle-shutdown mid-run; re-spawn it if reconnects keep failing.
            if env_file is not None and consecutive_failures >= max(1, int(respawn_after_failures)):
                now = time.monotonic()
                if last_respawn_at is None or (now - last_respawn_at) >= max(1.0, float(respawn_cooldown)):
                    last_respawn_at = now
                    try:
                        owner_process = spawn_confirmation_owner_process(env_file=env_file, listen_url=url)
                        print_fn(
                            "🚀 ",
                            f"Confirmation owner unreachable after {consecutive_failures} attempts; "
                            f"re-spawned pid={owner_process.pid} for {url}",
                        )
                    except Exception as spawn_exc:
                        print_fn("❌ ", f"Failed to re-spawn confirmation owner for {url}: {spawn_exc}")

            await asyncio.sleep(max(0.5, float(reconnect_delay)))


async def record_matching_trade_update(
    event_data: Any, *, order_id: str, record_event: Callable[[str, dict[str, Any]], str],
) -> None:
    if str(event_data.order.id) != order_id:
        return
    event = convert_to_nytzone(event_data.model_dump())
    order = event.pop("order", {})
    record_event("confirmation", {**order, **event})


async def verify_confirmation_fanout(
    url: str,
    *,
    open_timeout: float = 5.0,
    read_timeout: float = 5.0,
    close_timeout: float = 20.0,
    ping_interval: float | None = None,
    ping_timeout: float | None = None,
) -> None:
    ws_ping_interval = _optional_float_env("CONFIRMATION_FANOUT_CLIENT_PING_INTERVAL", ping_interval)
    ws_ping_timeout = _optional_float_env("CONFIRMATION_FANOUT_CLIENT_PING_TIMEOUT", ping_timeout)
    ws_close_timeout = _optional_float_env("CONFIRMATION_FANOUT_CLIENT_CLOSE_TIMEOUT", close_timeout)
    resolved_close_timeout = float(close_timeout if ws_close_timeout is None else ws_close_timeout)

    async with websockets.connect(
        url,
        open_timeout=float(open_timeout),
        close_timeout=resolved_close_timeout,
        ping_interval=ws_ping_interval,
        ping_timeout=ws_ping_timeout,
    ) as websocket:
        message = await asyncio.wait_for(websocket.recv(), timeout=float(read_timeout))
        payload = json.loads(message)
        if not isinstance(payload, dict):
            raise RuntimeError(f"Confirmation owner at {url} sent a non-dict hello payload")

        payload_type = str(payload.get("type", "") or "").strip().lower()
        channel = str(payload.get("channel", "") or "").strip().lower()
        if payload_type != "hello" or channel != "trade_updates":
            raise RuntimeError(
                f"Confirmation owner at {url} responded with unexpected hello payload: {payload}"
            )


@asynccontextmanager
async def open_ready_confirmation_fanout(
    url: str,
    *,
    env_file: str | None = None,
    startup_timeout: float = 15.0,
):
    """Connect to a ready fanout, starting its owner if no server is listening."""
    async def connect():
        websocket = await websockets.connect(
            url,
            open_timeout=2.0,
            close_timeout=_optional_float_env("CONFIRMATION_FANOUT_CLIENT_CLOSE_TIMEOUT", 20.0) or 20.0,
            ping_interval=_optional_float_env("CONFIRMATION_FANOUT_CLIENT_PING_INTERVAL", None),
            ping_timeout=_optional_float_env("CONFIRMATION_FANOUT_CLIENT_PING_TIMEOUT", None),
        )
        try:
            message = await asyncio.wait_for(websocket.recv(), timeout=5.0)
            payload = json.loads(message)
            if not isinstance(payload, dict) or (
                payload.get("type") != "hello"
                or payload.get("channel") != "trade_updates"
            ):
                raise RuntimeError(f"Unexpected confirmation fanout hello from {url}: {payload}")
            if payload.get("upstream_ready") is not True:
                raise RuntimeError(
                    f"Confirmation owner at {url} cannot verify Alpaca stream readiness; "
                    "restart it with the current MachineTrader version"
                )
            return websocket
        except BaseException:
            await websocket.close()
            raise

    try:
        websocket = await connect()
    except asyncio.TimeoutError as exc:
        raise RuntimeError(
            f"Confirmation owner at {url} did not confirm an active Alpaca subscription"
        ) from exc
    except OSError:
        owner = spawn_confirmation_owner_process(env_file=env_file, listen_url=url)
        print(f"Started confirmation owner pid={owner.pid} for {url}")
        deadline = asyncio.get_running_loop().time() + startup_timeout
        last_error = None
        while True:
            try:
                websocket = await connect()
                break
            except (OSError, asyncio.TimeoutError) as exc:
                last_error = exc
                if owner.poll() is not None:
                    raise RuntimeError(
                        f"Confirmation owner exited before becoming ready at {url}"
                    ) from exc
                if asyncio.get_running_loop().time() >= deadline:
                    raise RuntimeError(
                        f"Confirmation owner did not become ready at {url}: {last_error}"
                    ) from exc
                await asyncio.sleep(0.25)
    try:
        yield websocket
    finally:
        await websocket.close()


async def submit_order_with_confirmations(
    trading_client: TradingClient,
    order_data: OrderRequest,
    *,
    env_file: str | None,
    record_event: Callable[[str, dict[str, Any]], str],
) -> None:
    """Submit once after connecting, then record updates through a terminal event."""
    client_order_id = order_data.client_order_id
    if not client_order_id:
        raise ValueError("A client order ID is required to match confirmations")
    url = resolve_confirmation_proxy_url(env_file=env_file)
    order_id = None
    try:
        async with open_ready_confirmation_fanout(url, env_file=env_file) as websocket:
            print(f"Listening for confirmations at {url}")
            print("Ensure the confirmation owner uses the account selected by the config file.")
            updates: asyncio.Queue[dict[str, Any] | Exception] = asyncio.Queue(maxsize=1024)

            async def receive_updates():
                try:
                    async for message in websocket:
                        payload = json.loads(message)
                        if not isinstance(payload, dict):
                            raise ValueError("Confirmation fanout sent a non-object message")
                        if payload.get("client_order_id") == client_order_id:
                            await updates.put(payload)
                except Exception as exc:
                    await updates.put(exc)
                else:
                    await updates.put(ConnectionError("Confirmation stream closed"))

            receiver = asyncio.create_task(receive_updates())
            try:
                # Let the receiver start before the blocking submission begins.
                await asyncio.sleep(0)
                if not updates.empty():
                    early_update = updates.get_nowait()
                    if isinstance(early_update, Exception):
                        raise early_update
                    raise RuntimeError("Received an order update before submitting the order")
                try:
                    response = await asyncio.to_thread(trading_client.submit_order, order_data=order_data)
                except Exception as exc:
                    raise RuntimeError(
                        f"Trade order submission failed: {exc}. The order may have been accepted; "
                        f"verify client_order_id {client_order_id} before retrying"
                    ) from exc

                order_id = response.id
                unit = "contracts" if order_data.position_intent is not None else "shares"
                print(
                    f"Submitted {order_data.side} order for {order_data.qty} {unit} of "
                    f"{order_data.symbol} with the order-id: {order_id}"
                )
                path = record_event("submission", convert_to_nytzone(response.model_dump()))
                print(f"Order appended to {path}")
                print("Waiting for terminal order confirmation...")

                while True:
                    update = await updates.get()
                    if isinstance(update, Exception):
                        raise ConnectionError(
                            f"Confirmation stream interrupted or invalid; "
                            f"updates may have been missed for order {order_id}: {update}"
                        ) from update
                    if str(update.get("id")) != str(order_id):
                        raise ValueError(f"Confirmation order ID does not match submitted order {order_id}")
                    path = record_event("confirmation", convert_to_nytzone(update))
                    print(f"Order confirmation: {update.get('event')} ({update.get('status')}); appended to {path}")
                    if is_terminal_order_status(update.get("status")) or normalize_broker_event_name(
                        update.get("event")
                    ) in {"fill", "canceled", "cancelled", "expired", "rejected", "replaced"}:
                        return
            finally:
                receiver.cancel()
                try:
                    await receiver
                except asyncio.CancelledError:
                    pass
    except Exception as exc:
        record_event("error", {
            "timestamp": datetime.now(NY_TZ).isoformat(),
            "symbol": order_data.symbol, "side": order_data.side, "id": order_id,
            "client_order_id": client_order_id, "error": str(exc),
        })
        if order_id is None:
            raise RuntimeError(f"Order not confirmed: {exc}") from exc
        raise RuntimeError(f"Order {order_id} confirmation failed: {exc}") from exc


def build_confirmation_owner_command(*, env_file: str | None = None, listen_url: str | None = None) -> list[str]:
    command = [sys.executable, "-m", "MachineTrader.confirm_stream_owner"]

    env_path = str(env_file or "").strip()
    if env_path:
        command.extend(["--config_file", env_path])

    listen_text = str(listen_url or "").strip()
    if listen_text:
        command.extend(["--listen-url", listen_text])

    return command


def spawn_confirmation_owner_process(
    *,
    env_file: str | None = None,
    listen_url: str | None = None,
) -> subprocess.Popen:
    repo_root = Path(__file__).resolve().parents[2]
    command = build_confirmation_owner_command(env_file=env_file, listen_url=listen_url)
    return subprocess.Popen(
        command,
        cwd=str(repo_root),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        env=os.environ.copy(),
    )