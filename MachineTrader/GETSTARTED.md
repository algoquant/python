### Run these scripts (change the directories):

Install MachineTrader\
  python3 -m pip install -e /Users/jerzy/Develop/Python/MachineTrader

Get live stock prices\
  python3 get_live_prices.py SPY --config_file /Users/jerzy/Develop/trading/config/config_example

Get live bar prices\
  python3 get_live_bars.py SPY --config_file /Users/jerzy/Develop/trading/config/config_example

Get live option chain\
  python3 get_live_options.py USO 2026-12-23 --config_file /Users/jerzy/Develop/trading/config/config_example


Download historical stock prices\

Get account info\
  python3 get_account_info.py --config_file /Users/jerzy/Develop/trading/config/config_example

Submit a market order\
  python3 submit_order.py SPY market buy 1 0.5 --config_file /Users/jerzy/Develop/trading/config/config_example

Submit a limit order\
  python3 submit_order.py SPY limit buy 1 0.5 --config_file /Users/jerzy/Develop/trading/config/config_example

Submit a limit order in the background\
    nohup python3 submit_order.py SPY --side buy --shares 1 --price 730.5 \
  --config_file /Users/jerzy/Develop/trading/config/config_example > submit_order.log 2>&1 &
View progress with tail -f submit_order.log

Submit an option order\
  python3 submit_order.py XLK --order-type option --side buy --shares 1 --option-type call --strike 164 --expiration 2026-12-24 --position-intent buy_to_open --config_file /Users/jerzy/Develop/trading/config/config_example

Submit an option limit order (choose an available contract)\
  python3 submit_order.py SPY --order-type option --side buy --shares 1 --option-type call --strike 730 --expiration 2027-01-15 --position-intent buy_to_open --price 2.50 --config_file /Users/jerzy/Develop/trading/config/config_example


Start the trade confirm stream:\
  python3 -m MachineTrader.confirm_stream_owner --config_file /Users/jerzy/Develop/trading/config/config_example

Subscribe to trade confirm stream\
  python3 stream_confirmations.py --config_file /Users/jerzy/Develop/trading/config/config_example


Start the live data proxy\
    python3 live_data_proxy.py SPY --config_file /Users/jerzy/Develop/trading/config/config_example

Read blotter\

Get open orders\
  python3 get_orders.py --config_file /Users/jerzy/Develop/trading/config/config_example

Cancel some open orders\
  python3 cancel_orders.py XLK --config_file /Users/jerzy/Develop/trading/config/config_example

Cancel all open orders\
  python3 cancel_orders_all.py --config_file /Users/jerzy/Develop/trading/config/config_example

Save to blotter\

Liquidate positions using market orders\
  python3 liquidate_positions_market.py --config_file /Users/jerzy/Develop/trading/config/config_example


Launch a strategy\
    python3 -m MachineTrader.strategies.master_driver SPY  --strategy MachineTrader.strategies.strat_ratchet_single:call_back --config_file /Users/jerzy/Develop/trading/config/config_example


