# MachineTrader

MachineTrader is the Python package in this workspace for running systematic trading strategies against Alpaca, replaying strategies against historical minute bars, and sharing the position, order, PnL, timestamp, and logging infrastructure used by those drivers.

The package lives at:

```text
/Users/jerzy/Develop/Python/MachineTrader
```

The project metadata lives in the package root:

```text
/Users/jerzy/Develop/Python/MachineTrader/pyproject.toml
```

## Overview

MachineTrader separates the trading system into four cooperating parts:

1. **Drivers** receive bars, coordinate strategy execution, interact with the broker, and write operational files.
2. **Strategies** calculate indicators and return trade requests or target positions.
3. **Helpers** implement shared argument parsing, market data, broker, position, PnL, timestamp, and file-writing behavior.
4. **Package entry points** make live, momentum, pairs, and backtest drivers runnable from any working directory after an editable install.

A strategy is intended to work with the same context whether its bars come from the live proxy, Alpaca, or a historical replay.

## Installation

From the MachineTrader project root:

```bash
cd /Users/jerzy/Develop/Python/MachineTrader
python3 -m pip install -e .
```

To validate the package metadata without installing it:

```bash
python3 -m pip install --dry-run --no-deps -e .
```

The package requires Python 3.10 or newer. Its declared dependencies include:

- `alpaca-py>=0.45.0`
- `numpy`
- `pandas`
- `python-dotenv`
- `websockets`

The Alpaca asset and market-data scripts use `alpaca-py`, not the deprecated
`alpaca-trade-api` package. `get_equities.py` also requires
`mysql-connector-python` and a configured MySQL database.

After installation, the package can be imported from any working directory:

```python
from MachineTrader.helpers.master_driver_core import MasterDriver
from MachineTrader.strategies.master_momentum import MasterMomentumDriver
```

### Market-data feeds

Scripts that request Alpaca stock data select the feed from `--feed`, then
`DATA_FEED` in the selected `--config_file`, and otherwise use `iex`. Supported
values are `iex` and `sip`. For example:

```bash
python3 scripts/get_live_prices.py SPY --feed sip --config_file /path/to/.env
```

For IEX, scripts use `ALPACA_TRADE_KEY` and `ALPACA_TRADE_SECRET` from the
selected configuration file for market data. Both must be present; inherited
environment variables and data-specific keys do not replace them. SIP retains
its existing data credential behavior.

Scripts report Alpaca market-data errors and stop rather than retrying or
placing orders with missing prices. Restart a streaming script or proxy after
resolving the problem. The fail-fast SDK stream uses alpaca-py's internal stream
loop because its public loop retries errors; verify compatibility when
upgrading alpaca-py.

Changing the feed can change market prices and trading decisions. The live data
proxy reads its feed at startup; restart it after changing `DATA_FEED`.
For compatibility, `--env-file` and `--env_file` remain aliases for `--config_file`.

### Option-chain CSV

Export all active calls and puts for an underlying and expiration:

```bash
python3 scripts/get_live_options.py USO 2026-12-23 --config_file /path/to/.env
python3 scripts/get_live_options.py SPY 2027-01-15 --config_file /path/to/.env
```

The positional arguments are the underlying symbol and expiration date
(`YYYY-MM-DD`). Replace the dates with an expiration available for the symbol.
The script uses `ALPACA_TRADE_KEY` and `ALPACA_TRADE_SECRET` from the selected
file. The trading endpoint defaults to Alpaca's paper endpoint; set
`ALPACA_BASE_URL` in the file to use the live trading endpoint with live keys.
It creates a new timestamped `options_SYMBOL_EXPIRATION_*.csv` in
`LOG_DIR` (falling back to the process environment and then the current
directory). Calls appear to the left of the
strike and puts to the right, with contract symbols at the outer edges.
IV is expressed as a percentage. Contracts without a matching opposite-side
contract or market data are retained with blank fields.

For example, the CSV has the following columns and an illustrative row:

```csv
Call Symbol,Call OI,Call Vol,Call Delta,Call IV (%),Call Chg,Call Bid,Call Ask,Call Last,Strike,Put Last,Put Bid,Put Ask,Put Chg,Put IV (%),Put Delta,Put Vol,Put OI,Put Symbol
USO261223C00070000,50,12,0.25,57.49,0.25,1.30,1.40,1.35,70,1.50,1.45,1.55,0.30,58.00,-0.75,8,40,USO261223P00070000
```

If no active contracts match, the CSV contains only its header.
Open interest comes from contract metadata and may be from an earlier date.
Volume is the daily bar for the latest US trading session; change is the
latest trade minus the preceding session's close, when available. Missing bars,
closes, or snapshots remain blank. Data from the contract list, snapshots and
bars is retrieved separately and is not an atomic snapshot. Alpaca chooses
the option snapshot feed based on the account's entitlements: indicative data
is delayed and its quotes are modified, while OPRA requires the corresponding
subscription. Daily bars use Alpaca's historical-bars endpoint and its default
entitlement-dependent timing. These values may therefore differ from the
Alpaca website; the script stops if a required API request fails.

### Script symbols

Symbol-driven scripts select symbols from CLI arguments, then the CSV specified
by `--symbol-file-name` (also `--symbol_file_name` or `--SYMBOL_FILE_NAME`),
then `SYMBOL_FILE_NAME` in the selected configuration file, then its
`STRATEGY_SYMBOLS`. CSV files have a header and symbols in their first column.
CLI paths are relative to the current directory; config-file paths are relative
to the configuration file's directory. An unreadable or empty selected CSV is an
error. Single-symbol scripts use the first configured symbol.

For scripts requiring quantities, CLI quantities override matching entries in
the CLI CSV, then the config-file CSV, then `STRATEGY_QUANTITY`. CSV quantity
columns may be named `quantity`, `qty`, `shares`, or `amount`.
When no symbols are specified or configured,
liquidation scripts retain their all-positions behavior.
`get_orders.py` instead retrieves all open orders in the configured account
when no CLI symbols or symbol CSV are supplied; it does not apply configured
strategy symbols. It reads trading credentials from the selected config file
and saves `open_orders_YYYYMMDD.csv` in its log directory.

## Package layout

```text
MachineTrader/
├── __init__.py
├── confirm_stream_owner.py
├── pyproject.toml
├── helpers/
├── scripts/
└── strategies/
```

## Driver architecture

All drivers follow the same broad lifecycle:

```text
parse arguments and environment
        |
        v
create strategy callbacks and driver
        |
        v
receive or replay a complete minute bar
        |
        v
process broker confirmations and local queues
        |
        v
run the strategy callback
        |
        v
apply execution policy and submit/cancel orders
        |
        v
write heartbeat, state, blotter, and EOD output
```

The `MasterDriver` class in `helpers/master_driver_core.py` owns the common live orchestration. Specialized drivers inherit from it:

| Driver | Main class | Data and execution mode |
| --- | --- | --- |
| `master_driver.py` | `MasterDriver` | Live proxy bars and Alpaca broker |
| `master_momentum.py` | `MasterMomentumDriver` | Portfolio/momentum bar-driven execution |
| `master_backtest.py` | `MasterMomentumBacktestDriver` | Historical bars and simulated broker |
| `master_pairs.py` | `MasterPairsDriver` | Pair-bar transformation and live execution |

The first driver-migration slice is complete. `CommonDriver` currently owns shared environment hot reload, queue serialization, and basic submitted-order tracking. More broker-event and position-accounting methods can be moved there incrementally after focused validation. Trading-critical execution logic remains in the existing core until each extraction is tested.

## Driver commands

The console entry points are defined in `pyproject.toml`:

```bash
machinetrader-live
machinetrader-momentum
machinetrader-backtest
machinetrader-pairs
```

The equivalent module commands are useful during development:

```bash
cd /Users/jerzy/Develop/Python/MachineTrader

python3 -m MachineTrader.strategies.master_driver SPY \
    --strategy MachineTrader.strategies.strat_bollinger_bars:call_back \
    --config_file /Users/jerzy/Develop/trading/config/.env_strategy

python3 -m MachineTrader.strategies.master_momentum \
    --strategy MachineTrader.strategies.strat_trend:call_back \
    --config_file /Users/jerzy/Develop/trading/config/.env_momentum_trend

python3 -m MachineTrader.strategies.master_pairs \
    --strategy MachineTrader.strategies.strat_ratchet_single:call_back \
    --config_file /Users/jerzy/Develop/trading/config/.env_pairs
```

Inspect the exact options before running a driver:

```bash
python3 -m MachineTrader.strategies.master_driver --help
python3 -m MachineTrader.strategies.master_momentum --help
python3 -m MachineTrader.strategies.master_backtest --help
python3 -m MachineTrader.strategies.master_pairs --help
```

## Live driver

The live driver consumes bars from the configured data proxy and sends orders through Alpaca. A normal live run requires:

- a running bar proxy;
- a valid environment file with data and trading credentials;
- symbols supplied on the command line or by the environment file;
- a strategy callback that follows the strategy contract;
- an output directory for logs and the local position queue.

Example:

```bash
python3 -m MachineTrader.strategies.master_driver SPY \
    --strategy MachineTrader.strategies.strat_ratchet_single:call_back \
    --config_file /Users/jerzy/Develop/trading/config/.env_ratchet_spy
```

A strategy request does not submit an Alpaca order directly. The driver applies execution policy, including market-versus-limit choice, order tracking, cancellation, sign-flip handling, and broker-confirmation processing.

After a data proxy disconnect or connection error, live drivers retry after
60 seconds. Trade-confirmation stream retries are independent.

If the proxy's Alpaca WebSocket closes unexpectedly, the proxy restarts its
listener and retries the upstream connection after 60 seconds. Further
connection failures are retried at the same interval. Authentication and
other market-data errors still stop the proxy.

Do not use live credentials for a first import or syntax check. Use the no-op strategy and a non-trading environment when testing package wiring.

## Momentum driver

`master_momentum.py` is intended for a portfolio of symbols. The environment file normally supplies the symbol universe and per-symbol quantities. The momentum strategy calculates indicators for the complete bar snapshot, and the driver executes the returned deltas.

```bash
python3 -m MachineTrader.strategies.master_momentum \
    --strategy MachineTrader.strategies.strat_trend:call_back \
    --config_file /Users/jerzy/Develop/trading/config/.env_momentum_trend
```

The driver compares each new target with the local position maintained from broker confirmations. It must not repeatedly accumulate the same target delta while an earlier order is pending or rejected.

## Pairs driver

`master_pairs.py` converts two symbol bars into one synthetic pair bar before passing it through the normal strategy lifecycle. Pair construction belongs at the data boundary; order tracking, position queues, PnL, and logging are shared with the single-symbol driver.

A pair environment typically defines:

```text
STRATEGY_SYMBOL1=QQQ
STRATEGY_QUANTITY1=1
STRATEGY_SYMBOL2=XLK
STRATEGY_QUANTITY2=1
```

The pair driver calculates the synthetic bar from the configured quantities and uses one consistent pair symbol in state and heartbeat output.

## Backtesting

`master_backtest.py` reuses the momentum driver and replaces the live data source and broker with historical bars and a simulated broker.

```bash
python3 -m MachineTrader.strategies.master_backtest \
    --strategy MachineTrader.strategies.strat_trend:call_back \
    --config_file /Users/jerzy/Develop/trading/config/.env_momentum_trend \
    --date 2026-09-04
```

By default, bars are loaded from:

```text
/Users/jerzy/Develop/data/minutes/live
```

The expected file convention is:

```text
<SYMBOL>_<YYYYMMDD>.csv
```

For each bar, the simulator:

1. fills buy limits when the new low reaches the limit;
2. fills sell limits when the new high reaches the limit;
3. fills pending market orders at the new close;
4. applies fills to the local position queues;
5. passes the new bar and updated positions to the strategy;
6. keeps pending orders when their signed strategy delta is unchanged, or
    cancels and replaces them when that delta changes; and
7. waits for the next bar.

Unfilled orders can remain open for multiple bars. End-of-day liquidation
cancels remaining simulated orders before flattening positions.

Backtest output defaults to a separate directory below the configured log directory, so a replay does not overwrite live logs or the live position queue.

## Strategy contract

Strategies are loaded dynamically from a module and callable specification:

```text
module_name:function_name
```

Examples:

```text
MachineTrader.strategies.strat_ratchet_single:call_back
MachineTrader.strategies.strat_trend:call_back
MachineTrader.strategies.strat_smoke_noop:call_back
```

A callback receives a `StrategyContext`. It can use the current bar, strategy parameters, local positions, and indicator state. A callback returns one of the supported forms:

```python
# Signed deltas: positive means buy, negative means sell.
{"SPY": 2, "NVDA": -1}
```

A list of trade instructions or dictionaries containing a symbol and quantity is also supported. Returning `None` means no trade request for that bar.

Strategies should calculate signals and return intent. They should not call the Alpaca client directly, update broker positions, or submit a second copy of an order.

## Available strategies

| Module | Purpose |
| --- | --- |
| `strat_bollinger_bars.py` | Bollinger-style strategy using bar indicators |
| `strat_bollinger_bars_ema.py` | EMA/Bollinger strategy variant |
| `strat_bollinger_limit.py` | Bollinger strategy with limit-order behavior |
| `strat_cross.py` | Portfolio momentum/crossover strategy |
| `strat_ratchet.py` | Momentum ratchet strategy |
| `strat_trend.py` | Trending momentum strategy |
| `strat_trendpreopen.py` | Pre-open trend strategy variant |
| `strat_trendfromopen.py` | Strategy using the open as a reference |
| `strat_ratchet_single.py` | Ratchet position-sizing strategy |
| `strat_tanaka.py` | Tanaka-style reference-price strategy |
| `strat_smoke_noop.py` | No-op callback for wiring and smoke tests |

Strategy names are runtime inputs. Do not delete a strategy merely because it has no static import: the drivers intentionally load strategies dynamically.

## Shared helpers

| Helper | Responsibility |
| --- | --- |
| `master_driver_core.py` | Main live-driver orchestration |
| `common_driver.py` | Shared migration base for driver state/lifecycle slices |
| `driver_entrypoint_helpers.py` | CLI entrypoint construction and async startup |
| `parse_args.py` and `args.py` | Argument and environment parsing |
| `setup_strat.py` | Strategy setup and parameter preparation |
| `live_data.py` | Proxy/live bar handling |
| `backtest_sim.py` | Simulated clock, broker, API, and bar loading |
| `broker_orders.py` | Broker order operations and status handling |
| `order_management.py` | Shared order execution policy |
| `confirmation_stream.py` | Streaming broker confirmations |
| `calc_pnls.py` | Position and PnL calculations |
| `calc_ema.py` | Stateful EMA and z-score calculations |
| `timestamp_utils.py` | Timestamp normalization and New York conversion |
| `markets.py` | Market-calendar behavior |
| `file_handlers.py` | Strategy report and blotter output helpers |
| `heartbeat.py` | Heartbeat formatting and scheduling |
| `api_parsing.py` and `api_responses.py` | Broker response normalization |
| `pair_helpers.py` | Pair configuration and synthetic pair bars |
| `alpacasdk.py` | Alpaca API and trading abstractions |

Use these helpers instead of creating driver-local alternatives. Position queues and PnL must have one source of truth.

## Position queues and PnL

The local position queue is maintained from broker fill confirmations. Broker-reported positions are useful for reconciliation warnings, but should not overwrite the local queue or silently become the PnL source.

The signed-price convention is:

- long entry: negative price, for example `-734.00`;
- short entry: positive price, for example `734.00`.

For a fill in the same direction as the current position, the signed fill price is added to that symbol's queue. For an opposite-direction fill, the queue is matched according to the driver's position policy and realized PnL is updated immediately.

The driver is responsible for:

- filtering confirmations by tracked order ID;
- avoiding duplicate fill accounting;
- using the broker average fill price;
- updating the queue after confirmation;
- calculating realized and unrealized PnL from the local queue; and
- reporting broker/local mismatches without replacing local state.

## Environment configuration

## Trade blotters

Standalone scripts append trade submissions, confirmations, cancellations and
trade errors to one dated CSV:
`blotter_YYYYMMDD.csv` in `LOG_DIR` from the selected `--config_file`.
If the file exists, new rows are appended; the `event` column identifies the
kind of record. Market-data exports and strategy inventory files remain separate.

Both submission scripts accept an explicit limit price:

```bash
python3 scripts/submit_order.py SPY --side buy --shares 1 --price 730.5 --config_file /path/to/config.env
python3 scripts/submit_callback.py SPY --side buy --shares 1 --price 730.5 --config_file /path/to/config.env
```

For stocks, `--price` must be positive and finite. It implies a limit order,
takes precedence over `--order-type` and `--delta`, and does not request a
quote. Without it, the existing quote-and-delta pricing applies.

Both scripts also support single-leg option orders:

```bash
# Buy to open one call with a limit price.
python3 scripts/submit_order.py SPY --order-type option --side buy --shares 1 \
  --option-type call --strike 730 --expiration 2027-01-15 \
  --position-intent buy_to_open --price 2.50 --config_file /path/to/config.env

# Sell to close one call with a limit price.
python3 scripts/submit_callback.py SPY --order-type option --side sell --shares 1 \
  --option-type call --strike 730 --expiration 2027-01-15 \
  --position-intent sell_to_close --price 2.75 --config_file /path/to/config.env
```

Replace the example contract with one available in the account. The symbol is
the underlying, `--option-type` is `call` or `put`, and `--expiration` uses
`YYYY-MM-DD`. `--shares` is an explicit positive whole number of contracts,
not underlying shares. `--position-intent` is required and must match
`--side`: `buy_to_open`, `buy_to_close`, `sell_to_open`, or `sell_to_close`.
The scripts resolve an active, tradable contract through Alpaca. If multiple
contracts match, select one explicitly with `--option-symbol CONTRACT_SYMBOL`.

`--position-intent` specifies whether the order opens or closes an option
position:

| Position intent | Required side | Effect |
| --- | --- | --- |
| `buy_to_open` | `buy` | Open or increase a long option position. |
| `sell_to_close` | `sell` | Reduce or close a long option position. |
| `sell_to_open` | `sell` | Open or increase a short option position. |
| `buy_to_close` | `buy` | Reduce or close a short option position. |

These values apply to both calls and puts; `--option-type` selects which
contract to trade. For example, buy a call with `buy_to_open`, then sell that
call with `sell_to_close` to close it. Alpaca checks whether the requested
intent is permitted for the account and position.

For options, `--price` is the limit premium per underlying share; the contract
multiplier determines the total premium. Omitting `--price` submits a market
order, which does not constrain the execution price. Neither path requests
market quotes, and `--delta` is not accepted. The scripts do not cap option
quantities to existing positions; Alpaca validates the position intent,
permissions, buying power, and collateral. Selling to open can create
assignment obligations.

`scripts/submit_order.py` connects to `TRADE_PROXY_URL` before submitting,
starting the shared confirmation owner when the address is not listening. It
records streamed updates for its order and waits until a terminal event; it
does not poll order status. This workflow is also available through the shared
`submit_order_with_confirmations` helper. A stream interruption stops the script with an
error because missed updates cannot be replayed. Check the order before
retrying. The owner must use the same trading account as the selected config;
the fanout does not verify account identity. Restart an older owner if it
cannot report upstream readiness. Readiness tracking uses alpaca-py's internal
stream methods; verify compatibility when upgrading alpaca-py.

`scripts/submit_callback.py` shares the submission argument, quote, and order
helpers but retains its separate direct-stream and status-snapshot behavior.
When using quote-and-delta pricing, it validates both quote sides. It connects
its stream after submitting, so early updates may be missed.

Strategy processes append to `STRATEGY_NAME_blotter_YYYYMMDD.csv` using the
same shared blotter helpers.

A strategy environment file normally contains credentials, symbols, timing, indicator parameters, and output paths. Common parameters include:

```text
DATA_KEY=...
DATA_SECRET=...
TRADE_KEY=...
TRADE_SECRET=...
DATA_PROXY_URL=ws://localhost:8765
LOG_DIR=/Users/jerzy/Develop/trading/logs
STRATEGY_NAME=Ratchet
STRATEGY_SYMBOLS=SPY,NVDA
STRATEGY_QUANTITY=1,1
STRATEGY_START_TIME=09:30:00
STRATEGY_END_TIME=16:00:00
STRATEGY_EOD_FLATTEN=true
STRATEGY_ALPHA=0.9
STRATEGY_VOL_FLOOR=0.1
STRATEGY_RISK_PREMIUM=1.0
STRATEGY_LIMIT_SPREAD=1.0
```

Do not commit real credentials. Use a local environment file outside source control. The exact parameter names accepted by a driver are resolved by the shared argument and setup helpers; run the driver with `--help` to inspect them.

## Output files

Live and replay drivers can write several classes of output under the configured log directory:

- state and indicator snapshots;
- heartbeat records;
- trade blotter entries;
- positions and PnL records;
- end-of-day reports; and
- persisted local position queues.

For `strat_ratchet_single`, the heartbeat labels the EMA as `price_ema`.
The tick EMA and tick-to-bar streaming scripts also use `price_ema` as their
CSV column. They reject existing files with incompatible headers; move or
rename an older file, or use a different output directory, before restarting.

Backtests should write under a separate backtest output directory. Never use a live data or live log directory as a throwaway test target.

Strategies that log indicators append to `LOG_DIR/STRATEGY_NAME_ema.csv`.
Each row contains `timestamp`, `symbol`, `zscore`, `ema`, and `volatility`;
unavailable values are `NA`. The values retain each strategy's indicator
definitions; for `strat_sharpema`, `zscore` contains its SharpEMA signal and
`ema` its return EMA. The file spans trading days. Existing dated z-score,
EMA, and volatility files are left unchanged and are not imported.

Strategy EOD reports append to `LOG_DIR/STRATEGY_NAME_EODreports.csv`, unless
an explicit EOD report path is configured. Live drivers write them five minutes
after the exchange close on trading days, including early closes, independently
of bar arrivals, the strategy end time, and EOD liquidation. If started later,
the driver writes the report on startup. Each running driver writes at most once
per day; restarting it can append another report. Positions and PnL use the
local position queue and most recently available prices. Backtests advance their
simulated clock to the same reporting time even when no bar arrives then.

## Safe development workflow

Before changing a driver:

1. Run `python3 -m py_compile` on the affected package modules.
2. Import the driver and strategy without starting a broker stream.
3. Run the no-op strategy with a non-trading environment.
4. Use the backtest simulator for execution-policy changes.
5. Inspect the blotter, position queue, and PnL output together.
6. Only then run a paper-trading smoke session.

Useful checks:

```bash
cd /Users/jerzy/Develop/Python/MachineTrader
python3 -m py_compile *.py helpers/*.py strategies/*.py
python3 -m pip install --dry-run --no-deps -e .
python3 -m MachineTrader.strategies.master_driver --help
python3 -m MachineTrader.strategies.master_momentum --help
python3 -m MachineTrader.strategies.master_backtest --help
python3 -m MachineTrader.strategies.master_pairs --help
```

## Migration status

The package conversion is being performed incrementally to protect live execution behavior.

Completed first-stage work:

- made `MachineTrader/` a standalone project with its own `pyproject.toml`;
- configured setuptools to package `MachineTrader`, `MachineTrader.helpers`, and `MachineTrader.strategies` from this project root;
- added editable-install driver entry points;
- moved selected shared driver behavior into `helpers/common_driver.py`;
- kept existing driver module names and CLI commands compatible; and
- removed the broken legacy `AlpacaSDK` alias from package initialization.

The next safe migration slices are broker confirmation ingestion, queue loading and persistence, and then the remaining shared order-management state. Each slice should be compiled and import-tested before the next one is moved.
