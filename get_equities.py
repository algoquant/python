"""Synchronize active Alpaca assets into a local MySQL equities table.

This script requires mysql-connector-python, reads Alpaca trading settings
from --config_file, and creates or updates rows in its hard-coded local
database. Review the connection settings before running; this command modifies
the database.

Example::

    python3 get_equities.py --config_file /path/to/config.env
"""

import os
import sys
import datetime
import time

import mysql.connector
from alpaca.trading.enums import AssetBorrowStatus
from dotenv import load_dotenv

from MachineTrader.helpers.assets import fetch_active_assets
from MachineTrader.helpers.parse_args import (
    add_config_file_argument,
    create_script_arg_parser,
    parse_script_arguments,
)

parser = create_script_arg_parser(description="Sync Alpaca equities.")
add_config_file_argument(parser, include_symbol_file=False, required=True)
args = parse_script_arguments(parser)
load_dotenv(args.env_file)
con = mydb = mysql.connector.connect(user='root', password='waWWii21156!', host='127.0.0.1', database='pts')

timestamp = int(time.time())
localtime = time.ctime(timestamp)
print("\nLocal time:", localtime)

uxs = str(timestamp)

sql = "CREATE TABLE IF NOT EXISTS `equities` (`name`varchar(255), `status` varchar(20), `shortable` char(5), `tradeable` char(5), `marginable` char(5), `easy_to_borrow` char(5), `exchange` varchar(10), `id` varchar(100), `symbol` varchar(10), PRIMARY KEY (`symbol`)) ENGINE=InnoDB DEFAULT CHARSET=latin1"

print(sql)
cursor = con.cursor()
cursor.execute(sql)
con.commit()
cursor.close()


# Dan'Account 1

# Get a list of all active assets.
active_assets = fetch_active_assets(
	os.getenv("ALPACA_TRADE_KEY", ""),
	os.getenv("ALPACA_TRADE_SECRET", ""),
	os.getenv("ALPACA_BASE_URL", "https://paper-api.alpaca.markets"),
)
#print(active_assets)

for asset in active_assets:
	symbol = str(asset.symbol)
	name = str(asset.name)
	marginable = str(asset.marginable)
	if asset.borrow_status is not None:
		easy_to_borrow = str(asset.borrow_status == AssetBorrowStatus.EASY_TO_BORROW)
	else:
		easy_to_borrow = str(asset.easy_to_borrow)
	tradeable = str(asset.tradable)
	shortable = str(asset.shortable)
	id = str(asset.id)
	exchange = asset.exchange.value
	status = asset.status.value

	name = name.replace("'","")
	
	#print(symbol, marginable, easy_to_borrow, tradeable, shortable, id, exchange, status)
	
	
	sql = "replace into equities (symbol, name, marginable, easy_to_borrow, tradeable, shortable, id, exchange, status) values ('" +symbol+ "', '" +name+ "', '" +marginable+ "', '" +easy_to_borrow+"', '" +tradeable+"', '" +shortable+"', '" +id+"', '" +exchange+"', '" +status+ "')"
	print(sql)
	cursor = con.cursor()
	print ("sql:", (sql))
	cursor.execute(sql)
	con.commit()
	cursor.close()
	
	