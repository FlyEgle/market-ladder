"""Repository resources and user data paths."""

from pathlib import Path
from sysconfig import get_path

CHECKOUT = Path(__file__).resolve().parent.parent
IN_CHECKOUT = (CHECKOUT / "web" / "templates" / "index.html").is_file()
ROOT = CHECKOUT if IN_CHECKOUT else Path.cwd()
RESOURCES = CHECKOUT if IN_CHECKOUT else Path(get_path("data")) / "share" / "market-ladder"
CONFIG_DIR = RESOURCES / "config"
DATA_DIR = ROOT / "data"
WEB_DIR = RESOURCES / "web"
DATABASE = DATA_DIR / "market.sqlite3"
OFFLINE_PAGE = ROOT / "index.html"
EXCLUDED_STOCKS = CONFIG_DIR / "excluded_stocks.txt"
