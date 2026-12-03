import os
from pathlib import Path

from monitor_core import Monitor
from monitor_ui import run
from windows_alerts import notify


def main():
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    app = Path(__file__).resolve().parent
    install = app.parent if app.name == "app" else app
    run(Monitor(local / "TeamShopPriceMonitor", notifier=notify, shop_list=install / "常用店铺.json"))


if __name__ == "__main__":
    main()
