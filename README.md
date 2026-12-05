# 头车、二车和三车价格监控

在 Windows 桌面上每五分钟查看 ChatGPT Team 头车、二车和三车的价格。程序从 PriceAI 发现店铺，也直接读取店铺目录，因此店铺刚上架、还没有进入聚合榜单的商品也能参与比价。

**下载使用**　从 [GitHub Releases](../../releases/latest) 下载 Windows x64 压缩包，完整解压，双击 **二车三车价格监控.exe**。包内自带 Python。窗口打开后会自动采样，可在「采样状态」查看各店进度。运行需要 64 位 Windows 和 .NET Framework 4.x。

## 报价、趋势与提醒

- **在一张图上比较三个车次。** 浅色首页用蓝色圆点标记头车、赭橙色菱形标记二车、紫色方点标记三车，空心点表示到期待核。默认显示近 10 小时的最低总价，可切换每小时估价，以及近 1、3、6、24 小时、当天、近 7 天和近 14 天的历史。总价图上的绿色虚线标出当前启用的提醒门槛。鼠标移到数据点可对照三个车次在同一时段的最低报价和店铺。
- **查看本轮报价。** 新一轮开始时清空报价表，PriceAI 与不同平台的店铺并行读取。店铺返回后，表格陆续显示当轮读到的头车、二车和三车报价。整轮结束时更新趋势和低价提醒。查看某件商品此前的价格，可选中它并点「价格历史」。
- **找到曲线对应的商品。** 双击数据点打开商品。点「全部报价」查看三个车次的明细，也可从各车次的价格区进入对应的报价表，核对商品是否参与最低价比较。
- **看实际起购成本。** 总价按单件价乘最低起购量计算。小时估价按总价除以剩余可用小时计算，只标质保时长的商品小时价留空。历史点使用采样当时的剩余时间。
- **设置到价提醒。** 三个车次共用一个人民币起购总价门槛。默认低于 15 元时发 Windows 通知。可调整金额、选择是否包含等于门槛的报价，或取消勾选「启用到价提醒」暂停所有自动通知。整轮结束时按原店核实的有效库存判断，持续同价只提醒一次。点击 Windows 通知可打开商品。
- **用邮件接收到价提醒。** 进入「到价提醒」→「邮件设置」，填写收件地址、发件账号和发件服务提供的 SMTP 授权码，再点「保存设置」和「发送测试邮件」。在收件箱确认测试邮件后，勾选「启用到价邮件」并再次保存。自动投递需同时开启到价提醒和到价邮件。发件服务默认预填 QQ 邮箱的 `smtp.qq.com`、465 端口和 SSL/TLS。[QQ 邮箱授权说明](https://docs.cloudbase.net/authentication-v2/method/email-login)
- **翻看本地历史。** 程序保存近 14 天的采样。重启后会自动读取，上一轮已消失的商品也能在「本地历史」找到。当前报价还可以按剩余可用时长筛选，例如筛出 10 小时以内的商品。
- **添加自己的店铺。** 在「店铺」粘贴店铺地址，导入浏览器保存的 PriceAI 报价页，或在启动器旁保存个人的 `常用店铺.json`。程序从多个 ChatGPT 相关公开榜单发现商家。16688 读取整店目录，链动每店每次读取一页并记住进度，云猫每次最多读 12 页。链动正常请求间隔 2 秒，平台明确限流后自动恢复 3 秒并保留更安全的间隔，遇到限流时转去读取其他平台。

监控在窗口打开期间运行。店铺、历史和缓存保存在 `%LOCALAPPDATA%\TeamShopPriceMonitor`。升级时先关闭上一版，将新版解压到另一个文件夹即可沿用本地记录。更多操作见[使用说明](./使用说明.txt)。

## 从源码运行

在 Windows 上安装含 Tk 的 64 位 Python 3.12，在仓库根目录打开 PowerShell，运行

```powershell
py -3.12 main.py
```

运行离线测试

```powershell
py -3.12 -m unittest discover -s . -p "qa*.py"
```

## 构建 Windows 便携包

构建脚本从本机 64 位 CPython 3.12 复制所需运行时，并使用系统 .NET Framework 的 C# 编译器生成启动器。选择一个尚未存在的输出目录。以下命令在仓库根目录执行。

```powershell
py -3.12 build_portable.py --destination dist-win64 main.py catalog_rules.py email_settings_view.py mail_delivery.py market_metrics.py monitor_core.py monitor_ui.py portable_shops.py price_history_view.py price_source.py public_fetch.py shop_catalog.py shop_import.py trend_view.py windows_alerts.py
Copy-Item -LiteralPath '使用说明.txt' -Destination 'dist-win64'
Compress-Archive -Path 'dist-win64/*' -DestinationPath 'TeamShopPriceMonitor-Windows-x64.zip'
```

便携包的 `runtime` 目录中附有 Python、Tcl 和 Tk 的许可说明。PriceAI 聚合数据使用其[官方公开快照](https://github.com/dimthink/PriceAI/blob/main/public/price-radar-api.md)，店铺的实际标价、库存和截止时间取决于原店。
