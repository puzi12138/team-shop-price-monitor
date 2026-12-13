# 头车、二车、三车与 Plus 价格监控

[English](README.md) · **简体中文**

在 Windows 桌面上自动监控 ChatGPT Team 头车、二车、三车，以及 ChatGPT Plus 的价格。程序从 PriceAI 和 AI Price Memory（PriceMemo）的公开报价目录发现商品与店铺，也直接读取店铺目录，因此店铺刚上架、还没有进入聚合目录的商品也能参与比价。

**下载使用**　从 [GitHub Releases](../../releases/latest) 下载 Windows x64 压缩包，完整解压，双击 **二车三车价格监控.exe**。包内自带 Python。窗口打开后会自动采样，可在「采样状态」查看各店进度。运行需要 64 位 Windows 和 .NET Framework 4.x。

自动扫描默认每 30 分钟一轮。点窗口右上角的间隔按钮，或打开「采样状态」，输入 1 到 1440 之间的整数分钟，点「保存间隔」。程序从最近一轮开始时计算下次扫描时间，重启后沿用已保存的设置。也可以随时点「立即刷新」。

## 报价、趋势与提醒

- **暂停或恢复 16688。** 在「店铺」页勾选「启用 16688」即可恢复采样。新安装时默认关闭，升级沿用已保存的设置。暂停期间，16688 原店及 PriceAI、PriceMemo 收录的该平台商品都从本轮报价中移除，也不参与新的趋势点或到价提醒。历史记录保留。重新开启后，程序按各店原有设置重新采样。
- **比较四类价格。** 首页可同图比较头车、二车、三车和 Plus，也可单看一类。默认看近 10 小时，可切换近 1、3、6、24 小时、当天，以及近 2、3、4、5、7、14 天。实线连接连续采样；中途缺少记录时，虚线连接前后两次实际报价。移到缺档处可见「暂无记录」。Plus 历史从升级后的第一次实际采样开始。仅出售短信验证或优惠资格的商品不计入 Plus 最低价。
- **从趋势找到商品。** 移到采样点可看价格和店铺，双击可打开商品。总价按单件价乘最低起购量计算。每小时估价按采样时的起购总价除以剩余可用小时计算。仅标质保时长的报价保留总价。
- **过滤无关商品。** 监控会排除单卖短信验证码、接码或取号的商品，Plus 比价也会排除明确标为「纯付」的付款码。在本轮报价或趋势图的实际报价点上右键选择「拉黑商品」，即可屏蔽同一商品链接和规格的店铺、PriceAI 与 PriceMemo 报价。在「本轮报价」→「商品黑名单」可恢复。
- **查看本轮报价。** 新一轮开始时清空报价表，店内报价陆续填入，原店核对结束后再显示聚合平台的新记录。「本轮报价」和「本地历史」可按店铺、PriceAI 或 PriceMemo 筛选。整轮结束时更新趋势和提醒。商品更新时间按来源提供的时间显示，与本机采样时间、来源记录时间分列。来源未提供更新时间时留有明确提示。
- **PriceMemo 公开目录。** 每轮分别读取头车、二车、三车和 Plus 四类目录，每类最多 50 组代表报价。查询近 2 小时内标记为有货的商品，结果缓存 5 分钟。同一商品链接只保留最新代表报价。能识别原店入口的记录会加入店铺，原店库存确认后才进入最低价趋势和到价提醒。
- **设置四套到价提醒。** 在「到价提醒」里分别设置四类商品的起购总价门槛、是否含等于、是否启用。升级会沿用原有金额、比较方式和开关作为四类的初始值。整轮重新核实库存和有效期后，再按对应类别判断。持续同价只提醒一次，补货或降价可再次触发。
- **通过邮件接收。** 每轮刷新结束后，有新提醒时只发一封邮件，汇总头车、二车、三车和 Plus 的达标商品、起购总价、店铺及链接。在「到价提醒」→「邮件设置」填写收发件地址和 SMTP 授权码，可测试并启用邮件。QQ 邮箱默认使用 `smtp.qq.com`、465 端口和 SSL/TLS。[QQ 邮箱授权说明](https://docs.cloudbase.net/authentication-v2/method/email-login)
- **筛选时长或翻看历史。** 报价页的「剩余时长」用于找还可以使用多久的商品，例如 2 天以内。趋势和「本地历史」的时间选择用于查看过去若干天的采样。程序保存近 14 天的价格记录，重启时自动读取。
- **添加自己的店铺。** 在「店铺」粘贴店铺地址，导入浏览器保存的 PriceAI 报价页，或在启动器旁保存个人的 `常用店铺.json`。16688 读取整店目录，链动每店每轮读取一页，单页请求最多 100 件。升级时会先按原页宽读完当前目录，再从首页启用新页宽。云猫每次最多读 12 页。链动各店共用请求间隔，平时为 2 秒。平台报告限流时先等待，再按 3 秒间隔读取。等待期结束满 24 小时，且新读到一页有商品的链动目录后，恢复 2 秒，遇到限流时转去读取其他平台。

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
py -3.12 build_portable.py --destination dist-win64 main.py catalog_rules.py email_settings_view.py mail_delivery.py market_metrics.py monitor_core.py monitor_ui.py portable_shops.py price_history_view.py price_source.py pricememo_source.py product_filter.py public_fetch.py shop_catalog.py shop_import.py smooth_chart.py trend_history.py trend_view.py windows_alerts.py
Copy-Item -LiteralPath '使用说明.txt' -Destination 'dist-win64'
Compress-Archive -Path 'dist-win64/*' -DestinationPath 'TeamShopPriceMonitor-Windows-x64.zip'
```

便携包的 `runtime` 目录中附有 Python、Tcl 和 Tk 的许可说明。PriceAI 聚合数据使用其[官方公开快照](https://github.com/dimthink/PriceAI/blob/main/public/price-radar-api.md)，PriceMemo 使用其[公开报价目录](https://ai.pricememo.cn/developers)。两者的实际标价、库存和截止时间都以原店核实结果为准。
