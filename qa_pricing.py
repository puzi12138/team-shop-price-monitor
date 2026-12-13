import unittest
from datetime import datetime, timedelta, timezone

from catalog_rules import expiry_status, is_non_plus_listing, is_verification_service, pricing_window, tier_for


BEIJING = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 3, 20, tzinfo=BEIJING)
TODAY = "2026-12-02T23:00:00Z"
OLD_LISTING = "2026-09-28T03:00:00Z"


class PricingWindowTests(unittest.TestCase):
    def assert_window(self, title, listed_at, expected):
        with self.subTest(title=title, listed_at=listed_at):
            self.assertEqual(pricing_window(title, listed_at, NOW), expected)
            self.assertEqual(expiry_status(title, listed_at, NOW), expected[0])

    def test_deadline_in_beijing_and_samples_at_different_times(self):
        deadline = datetime(2026, 12, 3, 23, tzinfo=BEIJING)
        title = "5x Team｜三车｜2026年12月3日23点踢"
        self.assert_window(title, OLD_LISTING, ("", 3.0, deadline))
        self.assert_window("三车 23:00踢", TODAY, ("", 3.0, deadline))
        self.assertEqual(pricing_window(title, OLD_LISTING, "2026-12-03T13:30:00Z"), ("", 1.5, deadline))
        self.assertEqual(pricing_window(title, OLD_LISTING, deadline), ("已到期", None, deadline))
        self.assertEqual(
            pricing_window(title, OLD_LISTING, deadline - timedelta(seconds=1)),
            ("", 1 / 3600, deadline),
        )

    def test_accepted_clock_formats(self):
        end_at_2230 = datetime(2026, 12, 3, 22, 30, tzinfo=BEIJING)
        for title in (
            "三车 12/3 22点半踢",
            "二车 12.3 22.30点左右弹性t",
            "三车 12月3日 晚上十点半踢",
            "三车 12月3日晚上十點三十分踢",
            "三车 晚十点半踢",
            "二车 截止时间为2026-12-03 22:30",
            "二车 使用至2026-12-03 22:30 质保1h",
            "三车 ３日２２：３０踢",
            "三车 3号约22点半踢",
            "三车 22点半弹性t",
            "三车 22:30北京时间踢",
            "三车 今晚十点半踢",
            "三车 明早发车，12/3 晚上十点半踢",
        ):
            self.assert_window(title, TODAY, ("", 2.5, end_at_2230))
        self.assert_window("三车 12/3 晚上十二点踢", None, ("", 4, datetime(2026, 12, 4, 0, tzinfo=BEIJING)))
        self.assert_window("三车 明晚十点半踢", TODAY, ("", 26.5, datetime(2026, 12, 4, 22, 30, tzinfo=BEIJING)))

    def test_source_date_required_for_original_listing(self):
        for title in ("三车 22:30踢", "二车 今天22:30踢", "二车 明天22:30踢", "二车 3号22点踢"):
            for listed_at in (None, OLD_LISTING, "2026-11-30T22:00:00+08:00", "2026-12-04T00:00:00+08:00"):
                self.assert_window(title, listed_at, ("到期待核", None, None))
        self.assert_window("三车 12/3 22点踢", OLD_LISTING, ("", 2.0, datetime(2026, 12, 3, 22, tzinfo=BEIJING)))
        self.assert_window("三车 12/3 22点踢", None, ("", 2.0, datetime(2026, 12, 3, 22, tzinfo=BEIJING)))
        self.assert_window("三车 12/3 22点踢", TODAY, ("", 2.0, datetime(2026, 12, 3, 22, tzinfo=BEIJING)))
        self.assert_window("三车 11.19 10.30点左右弹性t", None, ("已到期", None, datetime(2026, 11, 19, 10, 30, tzinfo=BEIJING)))
        self.assertEqual(
            pricing_window("二车 1号20点踢", "2026-12-29", "2026-12-31T20:00:00+08:00"),
            ("", 24.0, datetime(2027, 1, 1, 20, tzinfo=BEIJING)),
        )

    def test_explicit_month_and_day_on_reused_listing(self):
        title = "9席位二轮 G歌5x team，12.3 22点左右弹性t"
        deadline = datetime(2026, 12, 3, 22, tzinfo=BEIJING)
        checked_at = datetime(2026, 12, 3, 16, tzinfo=BEIJING)
        self.assertEqual(pricing_window(title, "2026-07-22", checked_at), ("", 6.0, deadline))
        self.assert_window(title, "2025-12-04", ("", 2.0, deadline))
        self.assert_window(title, "2025-12-03", ("到期待核", None, None))
        self.assert_window("二车 2026-12-03 22点踢", "2024-12-03", ("", 2.0, deadline))
        self.assert_window("二车 12.1 22点踢", "2026-12-02", ("到期待核", None, None))
        self.assert_window("二车 11.2 22点踢", OLD_LISTING, ("已到期", None, datetime(2026, 11, 2, 22, tzinfo=BEIJING)))
        self.assert_window("二车 11.1 22点踢", OLD_LISTING, ("到期待核", None, None))
        self.assert_window("二车 1.3 22点踢", OLD_LISTING, ("", 746.0, datetime(2027, 1, 3, 22, tzinfo=BEIJING)))
        self.assert_window("二车 1.4 22点踢", OLD_LISTING, ("到期待核", None, None))
        self.assertEqual(
            pricing_window("二车 12.31 22点踢", "2026-07-22", "2027-01-02T16:00:00+08:00"),
            ("已到期", None, datetime(2026, 12, 31, 22, tzinfo=BEIJING)),
        )
        self.assertEqual(
            pricing_window("二车 2.29 22点踢", "2025-07-22", "2028-02-28T20:00:00+08:00"),
            ("", 26.0, datetime(2028, 2, 29, 22, tzinfo=BEIJING)),
        )

    def test_fixed_usage_relative_to_customer_action(self):
        for title, hours in (
            ("二车 上车后 5 小时踢", 5),
            ("三车 上車後五個半小時踢", 5.5),
            ("二车 上车后可用5小时30分钟", 5.5),
            ("三车 上车后可用五小时三十分", 5.5),
            ("二车 入车后半小时踢", 0.5),
            ("二车 入车后1.5h踢", 1.5),
            ("二车 入车后一个半小时踢", 1.5),
            ("二车 上车后五小时半踢", 5.5),
            ("三车 下单后30min踢", 0.5),
            ("三车 上车后仅可用5小时", 5),
            ("三车 付款后四十五分钟下车", 0.75),
            ("三车 激活后可用3天", 72),
            ("三车 上车后约五小时左右踢", 5),
            ("三车 发车时间20点，购买后五小时踢，质保1h", 5),
            ("三车 上车后5小时踢，进车后5小时下车", 5),
            ("三车 上车后5小时踢，20点开车", 5),
        ):
            self.assert_window(title, OLD_LISTING, ("", hours, None))

    def test_warranty_and_unknown_start_do_not_create_hourly_price(self):
        for title in (
            "三车 质保24小时",
            "三车 质保：上车后可用5小时",
            "三车 12/3 23点开车，质保1小时",
            "二车 质保截止时间为 12月3日23点",
            "三车 发车后5h后踢",
            "三车 开车后五小时踢",
            "三车 上车后5小时内踢",
            "三车 上车后至少5小时踢",
            "三车 上车后0小时踢",
            "三车 22点不踢",
        ):
            self.assert_window(title, TODAY, ("", None, None))

    def test_ambiguous_or_conflicting_windows(self):
        for title in (
            "三车 上车后五小时踢，日内23点踢",
            "三车 上车后3小时踢或下单后5小时踢",
            "三车 上车后3小时踢或上车后5小时踢",
            "三车 21点踢或22点半踢",
            "三车 21点至22点半踢",
            "三车 21—22点半踢",
            "三车 21:00-22:30踢",
            "三车 22点前踢",
            "三车 22点以前踢",
            "三车 22点前自动踢",
            "三车 过夜9点踢",
            "三车 3号、4号17点踢",
            "三车 今天4号17点踢",
            "三车 6号22点踢",
            "三车 24点30踢",
            "三车 2026-02-30 22:00踢",
            "三车 2026-13-03 22:00踢",
            "三车 9999-12-31 24:00踢",
            "三车 上车后2至5小时踢",
            "三车 上车后5小时踢或随时踢",
            "三车 不保证上车后5小时踢",
        ):
            self.assert_window(title, TODAY, ("到期待核", None, None))
        self.assert_window("三车 19点前踢", TODAY, ("已到期", None, datetime(2026, 12, 3, 19, tzinfo=BEIJING)))

    def test_classification_still_holds(self):
        for title, context, tier in (
            ("５ｘ Ｔｅａｍ　２車", "", 2),
            ("5x Team 头车", "", 1),
            ("Team 首车", "", 1),
            ("5x Team 一轮", "", 1),
            ("第一车", "", 1),
            ("３號車", "team_car_rotation", 3),
            ("三轮｜Team 5x ｜23点半踢｜谷歌邮箱", "", 3),
            ("第三轮", "team_x5", 3),
            ("二车｜三车", "", None),
            ("Gemini三车", "", None),
            ("二车", "team_x1", None),
            ("头车二车", "", None),
            ("头车", "team_x1", None),
            ("不含头车", "", None),
            ("Team 5x 试用资格号 二车", "", None),
        ):
            with self.subTest(title=title):
                self.assertEqual(tier_for(title, context), tier)

    def test_plus_classification_requires_a_subscription_offer(self):
        for title, context, tier in (
            ("ＣｈａｔＧＰＴＰｌｕｓ 成品號", "", 4),
            ("Ｇ＿ＰＴ Plus 月卡｜菲区正规", "", 4),
            ("upi,gopay渠道 手搓plus 带账密2FA 质保一小时内首登 默认日抛", "", 4),
            ("PLUS 菲律宾自助充值卡密", "", 4),
            ("〖官方充值〗Codex Plus 1个月丨菲区代充", "", 4),
            ("官网直充 月卡", "ChatGPT Plus 正价代充", 4),
            ("ChatGPT Plus 月卡", "ChatGPT/Claude/Gemini", 4),
            ("Gemini Plus 会员", "chatgpt-plus", None),
            ("京东PLUS会员", "", None),
            ("WPS Plus 会员", "", None),
            ("音乐 Plus 会员", "", None),
            ("iPhone 15 Plus 月租", "", None),
            ("芒果TV Plus 充值月卡", "", None),
            ("Disney Plus 菲区会员充值", "chatgpt-plus", None),
            ("微软 Microsoft 365 Plus 会员", "", None),
            ("Apple One Plus 会员充值", "", None),
            ("甲店 Plus 会员", "Plus", None),
            ("ChatGPT Plus 半价链接", "chatgpt-plus", None),
            ("ChatGPT Plus 半价试用资格号", "chatgpt-plus", None),
            ("【仅反代无账密】 Codex Plus/Team2X 仅提供sub2/cpa格式下载", "chatgpt-plus", None),
            ("ChatGPT Plus 补差价", "", None),
            ("ChatGPT Plus 教程", "", None),
            ("ChatGPT Plus 二车", "", None),
            ("5x Team 头车｜也卖 GPT Plus 月卡", "", None),
            ("Team 头车（非 Plus）", "", 1),
            ("三车 5x Team 群内也聊plus", "", 3),
        ):
            with self.subTest(title=title, context=context):
                self.assertEqual(tier_for(title, context), tier)

    def test_plus_rejects_confirmed_misclassified_store_titles(self):
        not_plus = (
            "CDK 美+1codex 短效单次接马 自动化codex绑定 PLUS接马codex接马",
            "CDK 美+1codex 10次接马 自动化codex绑定 PLUS接马codex接马",
            "G（Plus特别优惠 首月 $10/月）仅Plus半价名额｜iCloud｜不是成品Plus｜不是代充",
            "ChatGPT Plus 半价名额",
            "plus账号专用长效换绑邮箱（不是成品Plus），针对账密2fa登录",
            "【free老号】已接马+RT｜Codex/网页双用｜不降智可开plus",
            "【有免费plus资格】顶级gm邮箱 codex free成品号",
            "【源头供应】opean ai 2xTeam ，额度高于plus｜成品号已接马，可用codex",
            "【官网正价直充】GO会员｜质保订阅30天｜支持未用卡密退款plus",
            "Gr0k Plus 稳定特殊渠道月卡独享成品号",
            "【质保一个月】GTP Plus网页镜像",
            "GPT Plus / Pro 会员代充 银行卡正规直充",
            "Codex Pro100 充值套餐【Pro5x】【质保订阅30天】【官方直充】Plus",
        )
        actual_plus = (
            "UPI 手搓plus 带账密2FA 未接🐴 默认日抛",
            "G!P!T-Plus独享成品号，支持登录网页，登录codex需接🐴",
            "Plus 一个月成品号 iCloud邮箱 实付账单 送接验证码",
            "GPT Plus 成品号（不是充值），质保25天不掉订阅",
            "Plus月卡｜菲区官方半价 Plus 卡付自助充值卡密（仅限半价优惠账号）",
            "open PLUS codex一个月半价plus资格专用｜OpenAI 半价充值开通 限优惠账号",
        )
        for title in not_plus:
            with self.subTest(title=title):
                self.assertTrue(is_non_plus_listing(title))
                self.assertIsNone(tier_for(title))
                self.assertIsNone(tier_for(title, "chatgpt-plus"))
        for title in actual_plus:
            with self.subTest(title=title):
                self.assertFalse(is_non_plus_listing(title))
                self.assertEqual(tier_for(title), 4)

    def test_single_purpose_verification_listings_are_excluded_from_all_four_categories(self):
        for title in (
            "【美国专线】OpenAI Plus/Codex 接马｜美国号码短信验证码｜页面手动取号",
            "OpenAI Plus/Codex 接码｜适用于 Plus 会员｜在线取号",
            "ChatGPT Plus会员注册专用｜美国号码短信验证码｜自助取号",
            "接码服务｜用于Plus会员首登",
            "接码服务（适用于 Plus 成品账号首登）",
            "ChatGPT Plus SMS verification code only",
            "Temporary phone number for ChatGPT Plus accounts｜SMS verification code",
            "ChatGPT Plus 接码",
            "Codex 接🐎服務｜手动取号",
            "CHATGPT PLUS 接-m｜单次验证码",
            "ChatGPT Plus 接​碼｜美区手机号出租",
            "ChatGPT Plus 簡訊驗證碼",
            "（一次性版）codex plus全球接马 高成功率 cdk发货 1分钟重置100%成功 强烈推荐 【自主换号】",
            "Codex Plus 全球接碼｜自助換號",
            "【Codex】【单次】codex plus全球接马 高成功率 cdk发货 1分钟重置100%成功",
            "【单次】Codex Plus 美国接码 CDK发货",
            "Codex Plus 全球接🐎",
            "ChatGPT Plus 多国接码 高成功率",
            "5x Team 头车｜仅售接🐎服务｜Plus 账号可用",
            "Team 二车专用 接玛平台",
            "三车用接马｜自助取号",
        ):
            with self.subTest(title=title):
                self.assertTrue(is_verification_service(title))
                self.assertTrue(is_non_plus_listing(title))
                for context in ("", "team_x5", "chatgpt-plus"):
                    self.assertIsNone(tier_for(title, context))

    def test_verification_instructions_preserve_account_lists(self):
        for title, tier in (
            ("UPI 手搓plus 带账密2FA 未接🐴 默认日抛", 4),
            ("ChatGPT Plus 已接马", 4),
            ("Plus 独享成品号｜账密 2FA｜未接马｜单次首登质保", 4),
            ("ChatGPT Plus 需要自行接码", 4),
            ("域名邮箱plus成品号，质保首登，登录codex需验证手机号", 4),
            ("Plus独享成品号｜未接玛｜账号+密码+2FA+取码链接", 4),
            ("GP Plus月卡（超稳成品号） 下单赠送接🐎服务", 4),
            ("ChatGPT Plus 1个月会员｜短信验证码登录", 4),
            ("ChatGPT Plus 成品号｜只提供短信验证码登录", 4),
            ("Plus成品号 带账密2FA 首登需短信验证码", 4),
            ("Plus 成品号 带账密2FA 未接码 可自助换号", 4),
            ("ChatGPT Plus account with 2FA, SMS verification code for first sign-in", 4),
            ("ChatGPT Plus 成品号｜仅接码后可登录", 4),
            ("5x Team 头车（自行接马）", 1),
            ("5x Team 二车｜上车后5小时踢｜带2FA", 2),
            ("5x Team 三车｜自助取号", 3),
        ):
            with self.subTest(title=title):
                self.assertFalse(is_verification_service(title))
                self.assertEqual(tier_for(title), tier)

    def test_plus_payment_tools_do_not_count_as_subscriptions(self):
        for title in (
            "1次UPI纯付CDK--开plus用（需自行提链）",
            "100次UPI纯付CDK--开plus用（需自行提链）",
            "ChatGPT Plus 仅提供付款码",
            "Plus 付款 CDK｜仅供付款",
        ):
            with self.subTest(title=title):
                self.assertTrue(is_non_plus_listing(title))
                for context in ("", "chatgpt-plus", "chatgpt-plus-recharge"):
                    self.assertIsNone(tier_for(title, context))
        for title in (
            "ChatGPT Plus 正常充值月卡，使用 UPI 卡付 CDK",
            "ChatGPT Plus 一个月会员兑换码，纯付费正规充值",
            "ChatGPT Plus 成品号 UPI 渠道 带账密2FA",
            "ChatGPT Plus 会员充值（不是纯付CDK），支付后开通",
            "ChatGPT Plus 正价代充，只付款即可自动开通",
        ):
            with self.subTest(title=title):
                self.assertFalse(is_non_plus_listing(title))
                self.assertEqual(tier_for(title), 4)


if __name__ == "__main__":
    unittest.main()
