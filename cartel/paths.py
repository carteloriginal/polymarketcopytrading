"""Fixed paths inside the standalone robot installation."""
from pathlib import Path


BOT_ROOT=Path(__file__).resolve().parents[1]
LOGS_DIR=BOT_ROOT/'logs'
