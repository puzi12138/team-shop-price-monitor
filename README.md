# ChatGPT Team and Plus Price Monitor

**English** · [简体中文](README.zh-CN.md)

This Windows desktop app tracks prices for three categories of ChatGPT Team listings (头车, 二车, and 三车) and for ChatGPT Plus. It discovers stores through PriceAI and AI Price Memory (PriceMemo) and reads their catalogs directly, so it can compare newly listed products before they appear in the aggregated rankings.

**Get started.** Download the Windows x64 ZIP from [GitHub Releases](../../releases/latest). Extract the entire archive and double-click **二车三车价格监控.exe**. The package includes Python. The app starts collecting prices when the window opens. Open **采样状态** to see each store’s progress. You’ll need 64-bit Windows and .NET Framework 4.x.

The app scans every 30 minutes by default. To change the interval, click the interval button in the upper-right corner or open **采样状态**. Enter a whole number of minutes from 1 to 1440 and click **保存间隔**. The app schedules the next scan from the start of the last one and remembers the setting across restarts. Click **立即刷新** to run a scan at any time.

## Prices, trends, and alerts

- **Pause or resume 16688.** Select **启用 16688** on the **店铺** tab to resume scanning. New installations start with this option off. Upgrades preserve your setting. While paused, the app removes 16688 listings from the current results, including those found through PriceAI and PriceMemo. They no longer contribute to new chart points or alerts. Existing history stays intact. When you turn scanning back on, the app uses each store’s previous settings.
- **Compare all four categories.** The home chart shows 头车, 二车, 三车, and Plus together or one at a time. It defaults to the last 10 hours. Other ranges include the last 1, 3, 6, or 24 hours, today, and the last 2, 3, 4, 5, 7, or 14 days. Solid lines connect consecutive observations. A dashed line connects the last observed price before a gap to the first one after it. Hover over a gap to see **暂无记录**. Plus history starts with the first actual observation after the upgrade. Listings that offer only SMS verification or discount eligibility do not count toward the lowest Plus price.
- **Find a product on the chart.** Hover over a data point to see the price and store. Double-click to open the listing. The minimum order total is the unit price multiplied by the minimum order quantity. The estimated hourly price is that total divided by the hours of use remaining at the time of the scan. If a listing gives only a warranty period, the app shows the total alone.
- **Filter unrelated products.** The app excludes standalone SMS codes, SMS reception services, and phone number listings. It also excludes payment codes explicitly labeled **纯付** from Plus comparisons. In the current results or on an observed chart point, right-click and select **拉黑商品** to hide matching listings from the store, PriceAI, and PriceMemo. A match requires the same product URL and variant. Restore a listing under **本轮报价 → 商品黑名单**.
- **View the current scan.** The table clears when a scan begins. Store prices appear as they arrive. New aggregator records appear after the store checks finish. Filter by source in **本轮报价** or **本地历史**. The app updates trends and alerts once the scan finishes. The product update time reported by the source appears separately from the local scan time and the aggregator’s observation time. The table indicates when a source provides no update time.
- **PriceMemo coverage.** The app requests up to 50 groups per category marked in stock within the past two hours. It keeps each representative listing’s own price and timestamp, uses the latest observation per product link, and caches responses for five minutes. It adds recognized stores for direct checks. Charts and alerts require stock confirmation from the original store during the current scan. The store’s own price takes priority.
- **Set a price alert for each category.** Under **到价提醒**, choose the minimum order total threshold for each category, whether an exact match qualifies, and whether to enable alerts. On upgrade, all four categories inherit your previous amount, comparison rule, and on/off setting. At the end of each scan, the app rechecks stock and expiration times before applying the relevant threshold. An unchanged price triggers only one alert. A restock or a price drop can trigger another.
- **Receive alerts by email.** When a scan produces new alerts, the app sends a single email listing the qualifying products across all four categories, their minimum order totals, stores, and links. Under **到价提醒 → 邮件设置**, enter the sender and recipient addresses and the SMTP authorization code. You can test and enable delivery there. QQ Mail defaults to `smtp.qq.com` on port 465 with SSL/TLS. See the [QQ Mail authorization instructions](https://docs.cloudbase.net/authentication-v2/method/email-login).
- **Filter by remaining time or browse past prices.** On the results page, **剩余时长** filters by how much usable time a product has left, such as two days or less. The time selectors on the chart and under **本地历史** show observations from previous days. The app keeps 14 days of price history and reloads it on startup.
- **Add your own stores.** Paste a store URL into **店铺**, import a PriceAI results page saved by your browser, or save your own `常用店铺.json` next to the launcher. The app also discovers merchants from several public ChatGPT rankings. It reads the entire catalog on 16688, one page per store per scan on 链动 (up to 100 products per request), and up to 12 pages at a time on 云猫. After an upgrade, it finishes the current catalog with the previous page size before applying the new size from page one. All 链动 stores share a two-second request interval. When the platform reports a rate limit, the app pauses requests to that platform, checks other platforms, and resumes at three-second intervals. It returns to two-second intervals once 24 hours have passed since the pause ended and it has read a new, nonempty 链动 catalog page.

Monitoring runs while the window is open. The app saves your store list, history, and cache in `%LOCALAPPDATA%\TeamShopPriceMonitor`. To upgrade and keep your local records, close the old version and extract the new one into a different folder. See the [user guide in Chinese](./使用说明.txt) for more details.

## Run from source

Install 64-bit Python 3.12 with Tk on Windows. Open PowerShell in the repository root and run

```powershell
py -3.12 main.py
```

Run the offline tests with

```powershell
py -3.12 -m unittest discover -s . -p "qa*.py"
```

## Build the portable Windows package

The build script copies the required runtime files from your local 64-bit CPython 3.12 installation and compiles the launcher with the system’s .NET Framework C# compiler. Choose an output directory that does not yet exist. Run these commands from the repository root.

```powershell
py -3.12 build_portable.py --destination dist-win64 main.py catalog_rules.py email_settings_view.py mail_delivery.py market_metrics.py monitor_core.py monitor_ui.py portable_shops.py price_history_view.py price_source.py pricememo_source.py product_filter.py public_fetch.py shop_catalog.py shop_import.py smooth_chart.py trend_history.py trend_view.py windows_alerts.py
Copy-Item -LiteralPath '使用说明.txt' -Destination 'dist-win64'
Compress-Archive -Path 'dist-win64/*' -DestinationPath 'TeamShopPriceMonitor-Windows-x64.zip'
```

The portable package includes the Python, Tcl, and Tk license notices in its `runtime` directory. PriceAI aggregate data comes from its [official public snapshots](https://github.com/dimthink/PriceAI/blob/main/public/price-radar-api.md). PriceMemo data comes from its [public catalog](https://ai.pricememo.cn/developers). Each store determines its actual prices, stock, and expiration times.
