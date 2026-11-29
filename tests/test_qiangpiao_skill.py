"""qiangpiao-12306 技能测试：站名解析、席位归一化、离线解析（不联网）。"""

from __future__ import annotations

import importlib.util
import re
import sys
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / ".fool" / "skills" / "qiangpiao-12306"
SCRIPT = SKILL / "scripts" / "qiangpiao.py"


def _load_skill():
    """按路径加载技能脚本（技能目录不是 python 包）。"""
    spec = importlib.util.spec_from_file_location("qiangpiao_skill", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


qp = _load_skill()


class StationResolveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.stations = qp.load_builtin_stations()

    def test_resolves_chinese_name(self) -> None:
        self.assertEqual(qp.resolve_station("北京", self.stations), "BJP")
        self.assertEqual(qp.resolve_station("深圳", self.stations), "SZQ")

    def test_passes_through_code(self) -> None:
        self.assertEqual(qp.resolve_station("TJP", self.stations), "TJP")

    def test_strips_city_suffix(self) -> None:
        self.assertEqual(qp.resolve_station("北京市", self.stations), "BJP")

    def test_unknown_station_raises(self) -> None:
        with self.assertRaises(ValueError):
            qp.resolve_station("不存在的站", self.stations)

    def test_empty_station_raises(self) -> None:
        with self.assertRaises(ValueError):
            qp.resolve_station("  ", self.stations)

    def test_original_project_cities_are_supported(self) -> None:
        """原项目硬编码过的这几个城市，现在也得能查。"""
        for name in ("天津", "南昌", "桂林", "西安", "深圳", "阜阳"):
            self.assertIn(name, self.stations, name)


class SeatNormalizeTest(unittest.TestCase):
    def test_available(self) -> None:
        seat = qp._normalize_seat("有", "二等座")
        self.assertTrue(seat["available"])
        self.assertIsNone(seat["count"])

    def test_none(self) -> None:
        seat = qp._normalize_seat("无", "二等座")
        self.assertFalse(seat["available"])
        self.assertEqual(seat["count"], 0)

    def test_count(self) -> None:
        seat = qp._normalize_seat("11", "硬卧")
        self.assertTrue(seat["available"])
        self.assertEqual(seat["count"], 11)

    def test_at_least(self) -> None:
        seat = qp._normalize_seat(">=10", "商务座")
        self.assertTrue(seat["available"])
        self.assertEqual(seat["count"], 10)

    def test_empty_means_not_applicable(self) -> None:
        seat = qp._normalize_seat("", "商务座")
        self.assertFalse(seat["available"])
        self.assertIsNone(seat["count"])

    def test_zero(self) -> None:
        seat = qp._normalize_seat("0", "二等座")
        self.assertFalse(seat["available"])
        self.assertEqual(seat["count"], 0)


class OfflineParseTest(unittest.TestCase):
    """用随包带的样例页面验证解析逻辑。"""

    @classmethod
    def setUpClass(cls) -> None:
        fixture = SKILL / "fixtures" / "123061.html"
        cls.trains = qp.parse_offline_html(
            fixture.read_text(encoding="utf-8", errors="replace")
        )

    def test_parses_trains(self) -> None:
        self.assertTrue(self.trains)
        self.assertEqual(self.trains[0]["train_code"], "G820")

    def test_parses_stations_and_times(self) -> None:
        first = self.trains[0]
        self.assertTrue(first["from_station"])
        self.assertTrue(first["to_station"])
        self.assertEqual(first["start_time"], "09:35")
        self.assertEqual(first["arrive_time"], "19:18")

    def test_parses_seats(self) -> None:
        first = self.trains[0]
        self.assertTrue(first["seats"])
        swz = first["seats"].get("swz")
        self.assertIsNotNone(swz)
        self.assertEqual(swz["label"], "商务座")
        self.assertEqual(swz["count"], 18)

    def test_no_hardcoded_credentials(self) -> None:
        """技能里不能有硬编码的账号密码，只能从环境变量读。

        这里不写具体值来比对（原项目的凭据是真密码，不能进仓库），
        而是用规则检查"没有把凭据写成字面量"。
        """
        text = SCRIPT.read_text(encoding="utf-8")
        pattern = re.compile(
            r"\b(?:username|passwd|password)\s*=\s*[\"'][^\"']+[\"']",
            re.IGNORECASE,
        )
        hits = pattern.findall(text)
        self.assertEqual(hits, [], f"技能里有硬编码的凭据：{hits}")

    def test_credentials_come_from_environment(self) -> None:
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("QIANGPIAO_USERNAME", text)
        self.assertIn("QIANGPIAO_PASSWORD", text)


class CliTest(unittest.TestCase):
    def test_selftest_passes(self) -> None:
        """技能自带的离线自检要能过。"""
        self.assertEqual(qp.selftest(), 0)

    def test_query_requires_arguments(self) -> None:
        parser = qp.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["query", "--from", "北京"])

    def test_place_order_is_opt_in(self) -> None:
        """不加 --place-order 就不能下单。"""
        parser = qp.build_parser()
        options = parser.parse_args([
            "grab", "--from", "北京", "--to", "上海", "--date", "2026-12-01",
            "--users", "张三",
        ])
        self.assertFalse(options.place_order)

        options = parser.parse_args([
            "grab", "--from", "北京", "--to", "上海", "--date", "2026-12-01",
            "--users", "张三", "--place-order",
        ])
        self.assertTrue(options.place_order)


if __name__ == "__main__":
    unittest.main(verbosity=2)
