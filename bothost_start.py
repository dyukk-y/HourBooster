import os
import runpy
import sys
from pathlib import Path

from src.storage import Database

db_path = Path("/app/data/hour_booster.sqlite3")
db = Database(db_path)
db.set_settings({
    "telegram_token": os.environ["BOT_TOKEN"].strip(),
    "allowed_user_id": os.environ["OWNER_ID"].strip(),
})
if db.get_setting("language") is None:  # keep the language chosen in the bot
    db.set_settings({"language": "ru"})
db.close()

sys.argv = ["HourBooster.py", "--database", str(db_path)]
runpy.run_path("HourBooster.py", run_name="__main__")
