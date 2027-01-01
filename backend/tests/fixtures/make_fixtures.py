"""生成脱敏合成的账单 fixtures（禁止真实账单）。

运行：``python backend/tests/fixtures/make_fixtures.py``
产出：wechat.csv(GBK) / alipay.csv(utf-8-sig) / alipay.xlsx /
      cmb.csv(GBK) / cmb.xlsx / cmb.pdf（文本表格）/ 
      wechat_screenshot.png（合成截图）/ encrypted_bills.zip（传统 ZipCrypto）/
      labels.json（人工标注基准）。

所有数据均为脱敏合成样例，不含任何真实账单信息。PDF 由内置最小 PDF 生成器
（Type0 / Identity-H / ToUnicode CMap）写出，``pdfplumber.extract_tables()``
可直接提取文本表格，无需 reportlab / fpdf 等第三方报告库；加密 ZIP 用标准
PKZIP ZipCrypto 流密码手写，标准库 ``zipfile`` 即可用密码解密。
"""

from __future__ import annotations

import csv
import hashlib
import json
import struct
import zlib
from pathlib import Path
from typing import Any

HERE: Path = Path(__file__).resolve().parent

ZIP_PASSWORD: str = "demo-zip-2025"
PDF_PASSWORD: str = ""

WECHAT_PREAMBLE: list[list[str]] = [
    ["微信支付账单明细"],
    ["微信昵称：示例用户（脱敏合成数据）"],
    ["账号：demo@example.invalid"],
    ["导出时间：2026-01-10 10:00:00"],
    ["导出类型：全部"],
    ["起始日期：2025-12-01 00:00:00"],
    ["终止日期：2025-12-31 23:59:59"],
    ["账单类型：全部"],
    ["说明：本文件为解析器单元测试用合成数据，不含任何真实账单信息"],
    ["注意：金额恒正，方向以「收/支」列表达；退款与还款按统计口径归一"],
    ["共 8 笔记录，以下为明细"],
    ["------------------------"],
]
WECHAT_HEADER: list[str] = [
    "交易时间", "交易类型", "交易对方", "商品", "收/支", "金额(元)",
    "支付方式", "当前状态", "交易单号", "商户单号", "备注",
]

ALIPAY_PREAMBLE: list[list[str]] = [
    ["支付宝交易明细（脱敏合成数据）"],
    ["账号：demo@example.invalid"],
    ["起始日期：2025-12-01"],
    ["终止日期：2025-12-31"],
    ["导出时间：2026-01-10 10:05:00"],
    ["说明：付款时间优先于交易创建时间；金额单位为元"],
    ["------------------------"],
]
ALIPAY_HEADER: list[str] = [
    "交易号", "商家订单号", "交易创建时间", "付款时间", "最近修改时间",
    "交易来源地", "类型", "交易对方", "商品名称", "金额（元）",
    "收/付款方式", "交易状态", "资金状态", "收/支", "备注",
]
ALIPAY_XLSX_HEADER: list[str] = [
    "交易时间", "交易类型", "交易对方", "商品名称", "金额(元)",
    "收/支", "支付方式", "交易号", "备注",
]

CMB_PREAMBLE: list[list[str]] = [
    ["招商银行信用卡对账单（脱敏合成数据）"],
    ["账单周期：2025-12-01 至 2025-12-31"],
    ["卡号：**** **** **** 1234"],
    ["说明：交易日为准，记账日仅保留在原始载荷中"],
    ["------------------------"],
]
CMB_HEADER: list[str] = ["交易日", "记账日", "交易摘要", "交易金额", "卡号末四位", "交易币种"]
CMB_XLSX_HEADER: list[str] = ["交易日期", "记账日期", "交易摘要", "人民币金额", "卡号末四位", "交易币种"]

# ---------------------------------------------------------------------------
# 中国银行交易流水（多页重复表头 + 日期/时间分列 + 占位符 + 单元格内换行）
# ---------------------------------------------------------------------------
BOC_PDF_PASSWORD: str = "123456"
BOC_HEADER: list[str] = [
    "记账日期", "记账时间", "币别", "金额", "余额", "交易名称",
    "渠道", "网点名称", "附言", "对方账户名", "对方卡号/账号", "对方开户行",
]
BOC_PAGE_WIDTH: int = 1000
BOC_PAGE_HEIGHT: int = 700
BOC_COLUMN_X: list[int] = [20, 95, 155, 200, 275, 350, 425, 495, 560, 650, 750, 840, 980]
BOC_PREAMBLE_PAGE_1: list[str] = [
    "中国银行交易流水明细清单",
    "交易区间： 2025-11-15 至2026-11-14 客户姓名： 示例用户 页数: 1 /2",
    "借记卡号： 6217850000000000 借方发生数： 7,266.52 贷方发生数： 7,748.17 行数: 6",
]
BOC_PREAMBLE_PAGE_2: list[str] = [
    "中国银行交易流水明细清单",
    "交易区间： 2025-11-15 至2026-11-14 客户姓名： 示例用户 页数: 2 /2",
    "借记卡号： 6217850000000000 借方发生数： 3,109.44 贷方发生数： 8,121.23 行数: 8",
]
_BOC_PLACEHOLDER: str = "----------"

# 每页行数固定 6 / 5，与真实流水「每页 15 行 + 每页重复表头」的形态同构
BOC_PAGES: list[list[list[str]]] = [
    [
        ["2026-11-13", "19:02:30", "人民币", "-1.60", "1,557.67", "网上快捷支付",
         "银企对接", _BOC_PLACEHOLDER, "支付宝-用户A", "支付宝-用户A", "90000002 N", _BOC_PLACEHOLDER],
        # 单元格内换行：真实 PDF 把长商户名折成两行，解析后必须合并成一行
        ["2026-11-09", "11:44:11", "人民币", "-60.00", "1,559.27", "网上快捷支付",
         "银企对接", _BOC_PLACEHOLDER, "财付通-示例科技\n股份有限公司",
         "财付通-示例科技\n股份有限公司", "Z9000000000001N", _BOC_PLACEHOLDER],
        # 无符号金额 = 收入（中行流水用「-」表达支出，收入不带符号）
        ["2026-09-20", "09:55:39", "人民币", "6,748.16", "7,150.74", "跨行转入",
         "柜台", _BOC_PLACEHOLDER, _BOC_PLACEHOLDER, "示例付款方", "6217000000000000", _BOC_PLACEHOLDER],
        ["2026-09-20", "09:50:12", "人民币", "-6,600.00", "402.58", "跨行转出",
         "柜台", _BOC_PLACEHOLDER, _BOC_PLACEHOLDER, "示例收款方", "6217000000000001", _BOC_PLACEHOLDER],
        ["2026-10-21", "08:12:32", "人民币", "-4,000.00", "1,816.66", "无卡支付",
         "卡组织线上/无\n卡交易", _BOC_PLACEHOLDER, _BOC_PLACEHOLDER, "示例用户",
         "6214830000000000", _BOC_PLACEHOLDER],
        # 对方账户名就是支付渠道本身：从卡里充值到支付宝 -> 资金搬移，不是消费
        ["2026-10-24", "17:32:07", "人民币", "-2.20", "1,745.46", "网上快捷支付",
         "银企对接", _BOC_PLACEHOLDER, "支付宝", "支付宝", "Z9000000000002N", _BOC_PLACEHOLDER],
    ],
    [
        ["2026-09-18", "10:00:00", "人民币", "-30.00", "1,730.46", "网上快捷支付",
         "银企对接", _BOC_PLACEHOLDER, "财付通-示例商户丙", "财付通-示例商户丙",
         "Z9000000000002N", _BOC_PLACEHOLDER],
        ["2026-09-17", "12:00:00", "人民币", "30.00", "1,760.46", "网上退款",
         "银企对接", _BOC_PLACEHOLDER, "财付通-示例商户丙", "财付通-示例商户丙",
         "Z9000000000002N", _BOC_PLACEHOLDER],
        ["2026-09-16", "08:00:00", "人民币", "-1,280.00", "1,730.46", "代收",
         "卡组织线上/无\n卡交易", _BOC_PLACEHOLDER, _BOC_PLACEHOLDER, "示例服务商",
         "900000000000008", _BOC_PLACEHOLDER],
        ["2026-09-15", "09:00:00", "人民币", "-8.80", "3,010.46", "网上快捷支付",
         "银企对接", _BOC_PLACEHOLDER, "支付宝-示例地铁", "支付宝-示例地铁",
         "90000002 N", _BOC_PLACEHOLDER],
        ["2026-09-14", "07:30:00", "人民币", "2.50", "3,019.26", "结息",
         "柜台", _BOC_PLACEHOLDER, _BOC_PLACEHOLDER, "中国银行", _BOC_PLACEHOLDER,
         _BOC_PLACEHOLDER],
        # 工资：交易类型是渠道名「跨行转账」，正数金额才是资金性质 -> income/收入
        ["2026-09-10", "09:30:00", "人民币", "6,748.17", "9,767.43", "跨行转账",
         "柜台", _BOC_PLACEHOLDER, "工资", "深圳示例科技有限公司",
         "6217000000000002", _BOC_PLACEHOLDER],
        # 信用卡还款：负数 + 资金搬移语义 -> 保持 neutral/还款
        ["2026-09-09", "20:00:00", "人民币", "-1,790.64", "3,019.26", "代收",
         "卡组织线上/无\n卡交易", _BOC_PLACEHOLDER, _BOC_PLACEHOLDER,
         "（特约）掌上生活还款", "900000000000008", _BOC_PLACEHOLDER],
        # 支付宝余额提现回卡：摘要含「提现」且是正数 -> 支付账户提现，neutral/转账（不是收入）
        ["2026-09-08", "18:00:00", "人民币", "1,340.56", "4,809.90", "网上快捷提现",
         "银企对接", _BOC_PLACEHOLDER, "支付宝余额提现", "示例本人",
         "6217000000000003", _BOC_PLACEHOLDER],
    ],
]


def boc_label(
    occurred_date: str, cents: int, direction: str, merchant: str, title: str
) -> dict[str, Any]:
    """中行流水的期望标注（分类走关键词/方向口径，不在此固定）。"""
    return {
        "occurred_date": occurred_date,
        "amount_cent": cents,
        "direction": direction,
        "merchant": merchant,
        "title": title,
    }



def label(
    date: str, cents: int, direction: str, category: str, merchant: str,
    title: str, serial: str | None, payment_method: str, original_direction: str,
) -> dict[str, Any]:
    """构造一条人工标注基准。"""
    return {
        "occurred_date": date,
        "amount_cent": cents,
        "direction": direction,
        "category": category,
        "merchant": merchant,
        "title": title,
        "raw_serial_no": serial,
        "payment_method": payment_method,
        "original_direction": original_direction,
    }


# 每条记录：cells = 原始表格行；label = 期望归一化结果
WECHAT_RECORDS: list[dict[str, Any]] = [
    {
        "cells": ["2025-12-01 08:30:00", "商户消费", "示例餐饮店", "午餐", "支出", "38.00",
                  "招商银行(1234)", "支付成功", "WX202512010001", "M001", ""],
        "label": label("2025-12-01", 3800, "expense", "餐饮", "示例餐饮店", "午餐",
                       "WX202512010001", "招商银行(1234)", "支出"),
    },
    {
        "cells": ["2025-12-02 12:15:20", "商户消费", "示例便利店", "饮料", "支出", "6.50",
                  "零钱", "支付成功", "WX202512020002", "M002", ""],
        "label": label("2025-12-02", 650, "expense", "购物", "示例便利店", "饮料",
                       "WX202512020002", "零钱", "支出"),
    },
    {
        "cells": ["2025-12-03 19:00:00", "退款", "示例电商", "退货退款", "收入", "25.00",
                  "零钱", "退款成功", "WX202512030003", "M003", "原单已退"],
        "label": label("2025-12-03", 2500, "income", "退款", "示例电商", "退货退款",
                       "WX202512030003", "零钱", "收入"),
    },
    {
        "cells": ["2025-12-04 09:00:00", "转账", "示例好友", "转账", "不计收支", "100.00",
                  "零钱", "转账成功", "WX202512040004", "M004", ""],
        "label": label("2025-12-04", 10000, "neutral", "转账", "示例好友", "转账",
                       "WX202512040004", "零钱", "不计收支"),
    },
    {
        "cells": ["2025-12-05 10:00:00", "信用卡还款", "招商银行", "信用卡还款", "不计收支", "500.00",
                  "招商银行(1234)", "还款成功", "WX202512050005", "M005", ""],
        "label": label("2025-12-05", 50000, "neutral", "还款", "招商银行", "信用卡还款",
                       "WX202512050005", "招商银行(1234)", "不计收支"),
    },
    {
        "cells": ["2025-12-06 11:00:00", "商户消费", "示例超市", "日用品", "支出", "1,234.56",
                  "招商银行(1234)", "支付成功", "WX202512060006", "M006", "含千分位"],
        "label": label("2025-12-06", 123456, "expense", "购物", "示例超市", "日用品",
                       "WX202512060006", "招商银行(1234)", "支出"),
    },
    {
        "cells": ["2025-12-07 12:00:00", "转账收款", "示例同事", "AA收款", "收入", "50.00",
                  "零钱", "已存入零钱", "WX202512070007", "M007", ""],
        "label": label("2025-12-07", 5000, "neutral", "转账", "示例同事", "AA收款",
                       "WX202512070007", "零钱", "收入"),
    },
    {
        "cells": ["2025-12-08 13:00:00", "退款", "示例网店", "部分退款", "支出", "12.00",
                  "零钱", "退款成功", "WX202512080008", "M008", "方向由支出翻转为收入"],
        "label": label("2025-12-08", 1200, "income", "退款", "示例网店", "部分退款",
                       "WX202512080008", "零钱", "支出"),
    },
]

# (编号, 交易创建时间, 付款时间, 类型, 交易对方, 商品名, 金额, 收/支, 支付方式, 备注, 期望标注)
ALIPAY_RECORDS: list[dict[str, Any]] = [
    {
        "cells": ["ALI202512010001", "B001", "2025-12-01 09:00:00", "2025-12-01 09:01:00",
                  "2025-12-01 09:02:00", "支付宝网站", "即时到账交易", "示例餐饮店", "午餐",
                  "38.00", "招商银行信用卡(1234)", "交易成功", "已支出", "支出", ""],
        "label": label("2025-12-01", 3800, "expense", "餐饮", "示例餐饮店", "午餐",
                       "ALI202512010001", "招商银行信用卡(1234)", "支出"),
    },
    {
        "cells": ["ALI202512020002", "B002", "2025-12-02 08:00:00", "2025-12-02 08:00:30",
                  "2025-12-02 08:01:00", "支付宝APP", "即时到账交易", "示例地铁", "地铁票",
                  "4.00", "网银支付", "交易成功", "已支出", "支出", ""],
        "label": label("2025-12-02", 400, "expense", "交通", "示例地铁", "地铁票",
                       "ALI202512020002", "网银支付", "支出"),
    },
    {
        "cells": ["ALI202512030003", "B003", "2025-12-03 15:00:00", "2025-12-03 15:00:10",
                  "2025-12-03 16:00:00", "支付宝网站", "退款", "示例电商", "退货退款",
                  "25.00", "网银支付", "退款成功", "已收入", "收入", ""],
        "label": label("2025-12-03", 2500, "income", "退款", "示例电商", "退货退款",
                       "ALI202512030003", "网银支付", "收入"),
    },
    {
        "cells": ["ALI202512040004", "B004", "2025-12-04 10:00:00", "2025-12-04 10:00:10",
                  "2025-12-04 10:01:00", "支付宝APP", "还款", "花呗", "花呗还款",
                  "300.00", "网银支付", "交易成功", "不计收支", "不计收支", ""],
        "label": label("2025-12-04", 30000, "neutral", "还款", "花呗", "花呗还款",
                       "ALI202512040004", "网银支付", "不计收支"),
    },
    {
        "cells": ["ALI202512050005", "B005", "2025-12-05 11:00:00", "2025-12-05 11:00:20",
                  "2025-12-05 11:01:00", "支付宝APP", "转账", "示例好友", "转账",
                  "80.00", "网银支付", "交易成功", "不计收支", "不计收支", ""],
        "label": label("2025-12-05", 8000, "neutral", "转账", "示例好友", "转账",
                       "ALI202512050005", "网银支付", "不计收支"),
    },
    {
        "cells": ["ALI202512060006", "B006", "2025-12-06 18:00:00", "2025-12-06 18:01:00",
                  "2025-12-06 18:02:00", "支付宝APP", "即时到账交易", "示例超市", "日用品",
                  "88.80", "招商银行信用卡(1234)", "交易成功", "已支出", "支出", ""],
        "label": label("2025-12-06", 8880, "expense", "购物", "示例超市", "日用品",
                       "ALI202512060006", "招商银行信用卡(1234)", "支出"),
    },
    {
        "cells": ["ALI202512070007", "B007", "2025-12-07 09:00:00", "2025-12-07 09:00:10",
                  "2025-12-07 09:01:00", "支付宝网站", "收入", "示例公司", "工资",
                  "8,000.00", "网银支付", "交易成功", "已收入", "收入", ""],
        "label": label("2025-12-07", 800000, "income", "收入", "示例公司", "工资",
                       "ALI202512070007", "网银支付", "收入"),
    },
    {
        "cells": ["ALI202512080008", "B008", "2025-12-08 20:00:00", "2025-12-08 20:00:30",
                  "2025-12-08 20:01:00", "支付宝APP", "即时到账交易", "示例书店", "图书",
                  "42.00", "网银支付", "交易成功", "已支出", "支出", ""],
        "label": label("2025-12-08", 4200, "expense", "教育", "示例书店", "图书",
                       "ALI202512080008", "网银支付", "支出"),
    },
]

CMB_RECORDS: list[dict[str, Any]] = [
    {
        "cells": ["2025-12-01", "2025-12-03", "示例餐饮店 消费", "-38.00", "1234", "CNY"],
        "label": label("2025-12-01", 3800, "expense", "餐饮", "示例餐饮店 消费",
                       "示例餐饮店 消费", None, "1234", ""),
    },
    {
        "cells": ["2025-12-03", "2025-12-05", "示例超市 消费", "-125.50", "1234", "CNY"],
        "label": label("2025-12-03", 12550, "expense", "购物", "示例超市 消费",
                       "示例超市 消费", None, "1234", ""),
    },
    {
        "cells": ["2025-12-06", "2025-12-07", "自动还款", "+500.00", "1234", "CNY"],
        "label": label("2025-12-06", 50000, "neutral", "还款", "自动还款",
                       "自动还款", None, "1234", ""),
    },
    {
        "cells": ["2025-12-08", "2025-12-09", "示例电商 退款", "+25.00", "1234", "CNY"],
        "label": label("2025-12-08", 2500, "income", "退款", "示例电商 退款",
                       "示例电商 退款", None, "1234", ""),
    },
    {
        "cells": ["2025-12-10", "2025-12-11", "示例地铁 出行", "-6.00", "1234", "CNY"],
        "label": label("2025-12-10", 600, "expense", "交通", "示例地铁 出行",
                       "示例地铁 出行", None, "1234", ""),
    },
    {
        "cells": ["2025-12-11", "2025-12-12", "利息收入", "+2.50", "1234", "CNY"],
        "label": label("2025-12-11", 250, "income", "收入", "利息收入",
                       "利息收入", None, "1234", ""),
    },
]


def write_csv(path: Path, preamble: list[list[str]], header: list[str],
              records: list[dict[str, Any]], encoding: str) -> None:
    """写出带多行说明头的 CSV。"""
    with path.open("w", encoding=encoding, newline="") as handle:
        writer = csv.writer(handle)
        writer.writerows(preamble)
        writer.writerow(header)
        for record in records:
            writer.writerow(record["cells"])


def alipay_xlsx_records() -> list[list[str]]:
    """把支付宝 CSV 记录转换为另一种表头别名的 XLSX 行。"""
    rows: list[list[str]] = []
    for record in ALIPAY_RECORDS:
        cells = record["cells"]
        serial = str(cells[0]).replace("ALI", "ALIX")
        rows.append([
            cells[3], cells[6], cells[7], cells[8], cells[9],
            cells[13], cells[10], serial, cells[14],
        ])
    return rows


def cmb_xlsx_records() -> list[list[str]]:
    """招行 XLSX 使用另一套列名别名，数据与 CSV 相同。"""
    return [list(record["cells"]) for record in CMB_RECORDS]


def write_xlsx(path: Path, preamble: list[list[str]], header: list[str],
               rows: list[list[str]]) -> None:
    """写出 XLSX（openpyxl 为后端核心依赖）。"""
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "账单明细"
    for row in preamble:
        sheet.append(row)
    sheet.append(header)
    for row in rows:
        sheet.append(row)
    workbook.save(str(path))
    workbook.close()


# ---------------------------------------------------------------------------
# 最小 PDF 生成器（文本表格，pdfplumber.extract_tables() 可提取）
# ---------------------------------------------------------------------------
def _pdf_stream(content: bytes) -> bytes:
    """构造带 /Length 的流对象体。"""
    return b"<< /Length " + str(len(content)).encode("ascii") + b" >>\nstream\n" + content + b"\nendstream"


def _pdf_text_hex(text: str, glyph_ids: dict[str, int]) -> str:
    """把字符串按自定义 glyph id 编码成 PDF 十六进制字符串。"""
    parts: list[str] = []
    for char in text:
        gid = glyph_ids.setdefault(char, len(glyph_ids) + 1)
        parts.append(f"{gid:04X}")
    return "".join(parts)


def _pdf_tounicode(glyph_ids: dict[str, int]) -> bytes:
    """构造 ToUnicode CMap，把自定义 glyph id 映射回 Unicode。"""
    lines: list[str] = [
        "/CIDInit /ProcSet findresource begin",
        "12 dict begin",
        "begincmap",
        "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
        "/CMapName /Adobe-Identity-UCS def",
        "/CMapType 2 def",
        "1 begincodespacerange",
        "<0000> <FFFF>",
        "endcodespacerange",
        f"{len(glyph_ids)} beginbfchar",
    ]
    for char, gid in glyph_ids.items():
        code = ord(char)
        if code <= 0xFFFF:
            unicode_hex = f"{code:04X}"
        else:  # 代理对（本 fixture 不出现，保留完整实现）
            value = code - 0x10000
            high = 0xD800 + (value >> 10)
            low = 0xDC00 + (value & 0x3FF)
            unicode_hex = f"{high:04X}{low:04X}"
        lines.append(f"<{gid:04X}> <{unicode_hex}>")
    lines += [
        "endbfchar",
        "endcmap",
        "CMapName currentdict /CMap defineresource pop",
        "end",
        "end",
    ]
    return ("\n".join(lines) + "\n").encode("ascii")


def write_pdf_table(path: Path, header: list[str], rows: list[list[str]]) -> None:
    """写出单页中文文本表格 PDF（带网格线，供 pdfplumber 提取）。"""
    table = [header] + rows
    columns: list[int] = [30, 120, 210, 390, 470, 540, 590]
    top: int = 340
    row_height: int = 28
    bottom: int = top - row_height * len(table)
    glyph_ids: dict[str, int] = {}

    commands: list[str] = ["q", "0.5 w", "0 0 0 RG", "0 0 0 rg"]
    for x in columns:
        commands.append(f"{x} {top} m {x} {bottom} l S")
    for index in range(len(table) + 1):
        y = top - index * row_height
        commands.append(f"{columns[0]} {y} m {columns[-1]} {y} l S")
    commands += ["BT", "/F1 10 Tf"]
    for row_index, row in enumerate(table):
        baseline = top - (row_index + 1) * row_height + 10
        for column_index, cell in enumerate(row[: len(columns) - 1]):
            x = columns[column_index] + 5
            hex_text = _pdf_text_hex(str(cell), glyph_ids)
            commands.append(f"1 0 0 1 {x} {baseline} Tm <{hex_text}> Tj")
    commands += ["ET", "Q"]
    content = ("\n".join(commands) + "\n").encode("ascii")
    cmap = _pdf_tounicode(glyph_ids)

    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 400] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /DemoFont /Encoding /Identity-H "
        b"/DescendantFonts [6 0 R] /ToUnicode 7 0 R >>",
        _pdf_stream(content),
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /DemoFont "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/DW 500 /FontDescriptor 8 0 R >>",
        _pdf_stream(cmap),
        b"<< /Type /FontDescriptor /FontName /DemoFont /Flags 4 "
        b"/FontBBox [0 -200 1000 900] /ItalicAngle 0 /Ascent 800 /Descent -200 "
        b"/CapHeight 700 /StemV 80 >>",
    ]

    buffer = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(buffer))
        buffer += f"{index} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    xref_offset = len(buffer)
    buffer += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    buffer += b"0000000000 65535 f \n"
    for offset in offsets:
        buffer += f"{offset:010d} 00000 n \n".encode("ascii")
    buffer += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode("ascii")
    path.write_bytes(bytes(buffer))


# ---------------------------------------------------------------------------
# 多页 PDF 生成器（中国银行流水形态）+ 手写 RC4-40/R3 标准加密（无第三方依赖）
# ---------------------------------------------------------------------------
# 32 字节口令填充串（PDF 1.7 §7.6.3.3 Algorithm 2 的固定常量）
_PDF_PAD: bytes = bytes((
    0x28, 0xBF, 0x4E, 0x5E, 0x4E, 0x75, 0x8A, 0x41, 0x64, 0x00, 0x4E, 0x56,
    0xFF, 0xFA, 0x01, 0x08, 0x2E, 0x2E, 0x00, 0xB6, 0xD0, 0x68, 0x3E, 0x80,
    0x2F, 0x0C, 0xA9, 0xFE, 0x64, 0x53, 0x69, 0x7A,
))


def _rc4(key: bytes, data: bytes) -> bytes:
    """RC4 流密码（PDF Standard 加密 /V 1 使用，纯标准库实现）。"""
    state = list(range(256))
    j = 0
    for i in range(256):
        j = (j + state[i] + key[i % len(key)]) & 0xFF
        state[i], state[j] = state[j], state[i]
    out = bytearray()
    i = j = 0
    for byte in data:
        i = (i + 1) & 0xFF
        j = (j + state[i]) & 0xFF
        state[i], state[j] = state[j], state[i]
        out.append(byte ^ state[(state[i] + state[j]) & 0xFF])
    return bytes(out)


def _pdf_pad_password(password: str) -> bytes:
    """口令补齐 / 截断到 32 字节。"""
    raw = password.encode("latin-1", errors="replace")[:32]
    return raw + _PDF_PAD[: 32 - len(raw)]


def _pdf_md5_chain(data: bytes, key_len: int = 5, rounds: int = 50) -> bytes:
    """R3 的迭代 MD5：先整体哈希，再过 50 轮「取前 key_len 字节再哈希」。"""
    digest = hashlib.md5(data).digest()
    for _ in range(rounds):
        digest = hashlib.md5(digest[:key_len]).digest()
    return digest[:key_len]


def _pdf_security(
    user_password: str, owner_password: str, permission: int, file_id: bytes
) -> tuple[bytes, bytes, bytes]:
    """按 Algorithm 3 / 2 / 5 计算 ``/O``、``/U`` 与文件密钥（RC4-40，R3）。"""
    owner_pad = _pdf_pad_password(owner_password or user_password)
    user_pad = _pdf_pad_password(user_password)
    owner_key = _pdf_md5_chain(owner_pad)
    entry_o = _rc4(owner_key, user_pad)
    for step in range(1, 20):
        entry_o = _rc4(bytes(byte ^ step for byte in owner_key), entry_o)
    file_key = _pdf_md5_chain(
        user_pad + entry_o + struct.pack("<i", permission) + file_id
    )
    entry_u = _rc4(file_key, hashlib.md5(_PDF_PAD + file_id).digest())
    for step in range(1, 20):
        entry_u = _rc4(bytes(byte ^ step for byte in file_key), entry_u)
    return entry_o, entry_u + _PDF_PAD[:16], file_key


def _pdf_object_key(file_key: bytes, object_number: int) -> bytes:
    """单对象密钥：MD5(文件密钥 + 对象号 + 世代号) 取前 min(n+5, 16) 字节。"""
    suffix = struct.pack("<I", object_number)[:3] + struct.pack("<I", 0)[:2]
    digest = hashlib.md5(file_key + suffix).digest()
    return digest[: min(len(file_key) + 5, 16)]


def _pdf_hex(value: bytes) -> str:
    """字节串 -> PDF 十六进制字符串字面量。"""
    return "<" + value.hex().upper() + ">"


def _pdf_table_content(
    header: list[str],
    rows: list[list[str]],
    column_x: list[int],
    top: int,
    row_height: int,
    glyph_ids: dict[str, int],
    preamble: list[str],
) -> bytes:
    """生成一页的表格绘制指令（网格线 + 每格文字，支持单元格内换行）。"""
    bottom = top - row_height * (len(rows) + 1)
    commands: list[str] = ["q", "0.5 w", "0 0 0 RG", "0 0 0 rg"]
    for x in column_x:
        commands.append(f"{x} {top} m {x} {bottom} l S")
    for index in range(len(rows) + 2):
        y = top - index * row_height
        commands.append(f"{column_x[0]} {y} m {column_x[-1]} {y} l S")
    commands += ["BT", "/F1 8 Tf"]
    # 页首说明文字（真实流水 PDF 在表格上方有「中国银行交易流水明细清单 / 借记卡号 …」）
    for index, line in enumerate(preamble):
        y = top + row_height * (len(preamble) - index) - 6
        commands.append(f"1 0 0 1 {column_x[0] + 2} {y} Tm <{_pdf_text_hex(line, glyph_ids)}> Tj")
    for row_index, row in enumerate([header] + rows):
        row_baseline = top - (row_index + 1) * row_height + 6
        for column_index, cell in enumerate(row[: len(column_x) - 1]):
            x = column_x[column_index] + 4
            lines = str(cell).split("\n")
            for line_index, line in enumerate(lines):
                baseline = row_baseline + 3 - line_index * 9
                commands.append(
                    f"1 0 0 1 {x} {baseline} Tm <{_pdf_text_hex(line, glyph_ids)}> Tj"
                )
    commands += ["ET", "Q"]
    return ("\n".join(commands) + "\n").encode("ascii")


def write_pdf_pages(
    path: Path,
    header: list[str],
    pages: list[list[list[str]]],
    *,
    preamble_per_page: list[list[str]] | None = None,
    column_x: list[int] | None = None,
    page_width: int = 842,
    page_height: int = 595,
    top: int = 470,
    row_height: int = 24,
    password: str = "",
) -> None:
    """写出**多页**中文文本表格 PDF；``password`` 非空时按 RC4-40/R3 加密。

    加密部分完全手写（RC4 + MD5，标准库），不引入 pikepdf / qpdf 依赖：
    ``/V 1 /R 3 /Length 40``，每个流用「文件密钥 + 对象号」派生的对象密钥加密。
    """
    columns = column_x or [30, 120, 210, 390, 470, 540, 590]
    glyph_ids: dict[str, int] = {}
    contents: list[bytes] = []
    for index, rows in enumerate(pages):
        preamble = (preamble_per_page[index] if preamble_per_page else []) or []
        contents.append(
            _pdf_table_content(header, rows, columns, top, row_height, glyph_ids, preamble)
        )
    cmap = _pdf_tounicode(glyph_ids)

    first_page_obj = 7
    kids = " ".join(f"{first_page_obj + 2 * i} 0 R" for i in range(len(contents)))
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{kids}] /Count {len(contents)} >>".encode("ascii"),
        b"<< /Type /Font /Subtype /Type0 /BaseFont /DemoFont /Encoding /Identity-H "
        b"/DescendantFonts [4 0 R] /ToUnicode 6 0 R >>",
        b"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /DemoFont "
        b"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
        b"/DW 500 /FontDescriptor 5 0 R >>",
        b"<< /Type /FontDescriptor /FontName /DemoFont /Flags 4 "
        b"/FontBBox [0 -200 1000 900] /ItalicAngle 0 /Ascent 800 /Descent -200 "
        b"/CapHeight 700 /StemV 80 >>",
        _pdf_stream(cmap),
    ]
    for index in range(len(contents)):
        page_obj = first_page_obj + 2 * index
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {page_width} {page_height}] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {page_obj + 1} 0 R >>"
            ).encode("ascii")
        )
        objects.append(_pdf_stream(contents[index]))

    file_id = hashlib.md5(b"bill-analyzer-boc-fixture").digest()
    encrypt_obj: bytes | None = None
    if password:
        permission = -3904
        entry_o, entry_u, file_key = _pdf_security(password, password, permission, file_id)
        encrypt_number = len(objects) + 2  # 下一个空闲对象号
        for index, body in enumerate(objects):
            object_number = index + 1
            if body.startswith(b"<< /Length"):
                # 流对象的流数据整体加密（/Length 不变）
                head, _, rest = body.partition(b"stream\n")
                data = rest[: -len(b"\nendstream")]
                objects[index] = head + b"stream\n" + _rc4(
                    _pdf_object_key(file_key, object_number), data
                ) + b"\nendstream"
        encrypt_obj = (
            f"<< /Filter /Standard /V 1 /R 3 /Length 40 /P {permission} "
            f"/O {_pdf_hex(entry_o)} /U {_pdf_hex(entry_u)} >>"
        ).encode("ascii")

    buffer = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(buffer))
        buffer += f"{index} 0 obj\n".encode("ascii") + body + b"\nendobj\n"
    if encrypt_obj is not None:
        offsets.append(len(buffer))
        buffer += (
            f"{len(objects) + 1} 0 obj\n".encode("ascii") + encrypt_obj + b"\nendobj\n"
        )
    xref_offset = len(buffer)
    buffer += f"xref\n0 {len(offsets) + 1}\n".encode("ascii")
    buffer += b"0000000000 65535 f \n"
    for offset in offsets:
        buffer += f"{offset:010d} 00000 n \n".encode("ascii")
    trailer = f"<< /Size {len(offsets) + 1} /Root 1 0 R"
    if encrypt_obj is not None:
        trailer += f" /Encrypt {len(objects) + 1} 0 R"
        trailer += f" /ID [{_pdf_hex(file_id)} {_pdf_hex(file_id)}]"
    trailer += " >>"
    buffer += (
        f"trailer\n{trailer}\nstartxref\n{xref_offset}\n%%EOF\n"
    ).encode("ascii")
    path.write_bytes(bytes(buffer))


# ---------------------------------------------------------------------------
# 合成截图 PNG（PIL 可用时绘制中文，否则退化为纯色 PNG）
# ---------------------------------------------------------------------------
def write_screenshot_png(path: Path) -> tuple[int, int]:
    """生成一张合成微信账单截图（不含任何真实账单信息）。"""
    width, height = 640, 420
    try:
        from PIL import Image, ImageDraw, ImageFont

        font_path = Path("C:/Windows/Fonts/msyh.ttc")
        font = ImageFont.truetype(str(font_path), 20) if font_path.is_file() else ImageFont.load_default()
        small = ImageFont.truetype(str(font_path), 15) if font_path.is_file() else ImageFont.load_default()
        image = Image.new("RGB", (width, height), (247, 248, 250))
        draw = ImageDraw.Draw(image)
        draw.rectangle([0, 0, width, 62], fill=(7, 193, 96))
        draw.text((20, 18), "微信支付 · 账单明细（合成样例）", fill=(255, 255, 255), font=font)
        rows = [
            ("2025-12-01 08:30", "示例餐饮店 午餐", "-38.00"),
            ("2025-12-02 12:15", "示例便利店 饮料", "-6.50"),
            ("2025-12-03 19:00", "示例电商 退款", "+25.00"),
        ]
        for index, (moment, title, amount) in enumerate(rows):
            y = 96 + index * 92
            draw.rectangle([16, y, width - 16, y + 78], fill=(255, 255, 255), outline=(226, 232, 240))
            draw.text((30, y + 10), moment, fill=(110, 118, 129), font=small)
            draw.text((30, y + 36), title, fill=(31, 41, 55), font=font)
            draw.text((width - 150, y + 30), amount, fill=(31, 41, 55), font=font)
        draw.text((20, height - 36), "脱敏合成数据 · 禁止替换为真实账单", fill=(140, 148, 160), font=small)
        image.save(str(path), format="PNG")
        return width, height
    except ImportError:
        # 无 Pillow 时仍写出合法的纯色 PNG（灰度），保证 fixture 存在
        raw = b"".join(b"\x00" + b"\xf7" * width for _ in range(height))
        compressed = zlib.compress(raw, 9)

        def chunk(tag: bytes, payload: bytes) -> bytes:
            return struct.pack(">I", len(payload)) + tag + payload + struct.pack(
                ">I", zlib.crc32(tag + payload) & 0xFFFFFFFF
            )

        png = b"\x89PNG\r\n\x1a\n"
        png += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
        png += chunk(b"IDAT", compressed)
        png += chunk(b"IEND", b"")
        path.write_bytes(png)
        return width, height


# ---------------------------------------------------------------------------
# 传统 ZipCrypto 加密 ZIP（标准库 zipfile 可解密）
# ---------------------------------------------------------------------------
def _crc_table() -> list[int]:
    """生成 PKZIP CRC32 查表。"""
    table: list[int] = []
    for index in range(256):
        value = index
        for _ in range(8):
            value = (value >> 1) ^ (0xEDB88320 if value & 1 else 0)
        table.append(value & 0xFFFFFFFF)
    return table


_CRC_TABLE: list[int] = _crc_table()


def _crc32_byte(char: int, crc: int) -> int:
    """单字节 CRC 推进（与 CPython ``zipfile._ZipDecrypter`` 一致）。"""
    return ((crc >> 8) ^ _CRC_TABLE[(crc ^ char) & 0xFF]) & 0xFFFFFFFF


def _zip_update_keys(keys: list[int], char: int) -> None:
    """按明文字节推进 ZipCrypto 三把密钥（原地更新）。"""
    keys[0] = _crc32_byte(char, keys[0])
    keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
    keys[2] = _crc32_byte((keys[1] >> 24) & 0xFF, keys[2])


def _zip_decrypt_byte(keys: list[int]) -> int:
    """生成当前密钥流字节。"""
    temp = (keys[2] | 2) & 0xFFFFFFFF
    return ((temp * (temp ^ 1)) >> 8) & 0xFF


def _zipcrypto_encrypt(data: bytes, password: str, crc: int) -> bytes:
    """用传统 ZipCrypto 加密裸数据，返回 12 字节头 + 密文。"""
    keys = [0x12345678, 0x23456789, 0x34567890]
    for byte in password.encode("utf-8"):
        _zip_update_keys(keys, byte)
    output = bytearray()
    header_plain = bytes([0x53, 0x21, 0x4B, 0x0C, 0x77, 0x1E, 0x35, 0x09, 0x62, 0x4A, 0x18])
    for plain in header_plain:
        output.append(plain ^ _zip_decrypt_byte(keys))
        _zip_update_keys(keys, plain)
    check_byte = (crc >> 24) & 0xFF
    output.append(check_byte ^ _zip_decrypt_byte(keys))
    _zip_update_keys(keys, check_byte)
    for plain in data:
        output.append(plain ^ _zip_decrypt_byte(keys))
        _zip_update_keys(keys, plain)
    return bytes(output)


def write_zipcrypto(path: Path, member_name: str, content: bytes, password: str) -> None:
    """手写单文件 STORED + ZipCrypto 加密的 ZIP（不依赖任何第三方库）。"""
    name = member_name.encode("ascii")
    crc = zlib.crc32(content) & 0xFFFFFFFF
    encrypted = _zipcrypto_encrypt(content, password, crc)
    dos_time = (12 << 11) | (0 << 5) | 0
    dos_date = ((2025 - 1980) << 9) | (12 << 5) | 1
    flags = 0x0001  # bit0 = encrypted
    local_header = struct.pack(
        "<IHHHHHIIIHH",
        0x04034B50, 20, flags, 0, dos_time, dos_date,
        crc, len(encrypted), len(content), len(name), 0,
    )
    local = local_header + name + encrypted
    central = struct.pack(
        "<IHHHHHHIIIHHHHHII",
        0x02014B50, 20, 20, flags, 0, dos_time, dos_date,
        crc, len(encrypted), len(content),
        len(name), 0, 0, 0, 0, 0, 0,
    ) + name
    cd_offset = len(local)
    end = struct.pack(
        "<IHHHHIIH",
        0x06054B50, 0, 0, 1, 1, len(central), cd_offset, 0,
    )
    path.write_bytes(local + central + end)


def main() -> None:
    """生成全部 fixture 文件与人工标注基准。"""
    write_csv(HERE / "wechat.csv", WECHAT_PREAMBLE, WECHAT_HEADER, WECHAT_RECORDS, "gbk")
    write_csv(HERE / "alipay.csv", ALIPAY_PREAMBLE, ALIPAY_HEADER, ALIPAY_RECORDS, "utf-8-sig")
    write_csv(HERE / "cmb.csv", CMB_PREAMBLE, CMB_HEADER, CMB_RECORDS, "gbk")

    xlsx_records = alipay_xlsx_records()
    write_xlsx(HERE / "alipay.xlsx", ALIPAY_PREAMBLE, ALIPAY_XLSX_HEADER, xlsx_records)
    write_xlsx(HERE / "cmb.xlsx", CMB_PREAMBLE, CMB_XLSX_HEADER, cmb_xlsx_records())

    # T05：招行 PDF 文本表格（pdfplumber.extract_tables() 可提取）
    write_pdf_table(
        HERE / "cmb.pdf", CMB_HEADER, [list(record["cells"]) for record in CMB_RECORDS]
    )

    # 中国银行交易流水：多页 + 每页重复表头；同一份内容另存一份 RC4-40/R3 加密件
    for file_name, password in (
        ("boc_statement.pdf", ""),
        ("boc_statement_encrypted.pdf", BOC_PDF_PASSWORD),
    ):
        write_pdf_pages(
            HERE / file_name,
            BOC_HEADER,
            BOC_PAGES,
            preamble_per_page=[BOC_PREAMBLE_PAGE_1, BOC_PREAMBLE_PAGE_2],
            column_x=BOC_COLUMN_X,
            page_width=BOC_PAGE_WIDTH,
            page_height=BOC_PAGE_HEIGHT,
            top=560,
            row_height=24,
            password=password,
        )

    # T05：合成截图 PNG（OCR 降级路径验证用）
    png_size = write_screenshot_png(HERE / "wechat_screenshot.png")

    # T05：传统 ZipCrypto 加密附件（内部为支付宝合成账单）
    zip_member = "alipay_bill.csv"
    zip_content = (HERE / "alipay.csv").read_bytes()
    write_zipcrypto(HERE / "encrypted_bills.zip", zip_member, zip_content, ZIP_PASSWORD)

    alipay_xlsx_labels: list[dict[str, Any]] = []
    for record in ALIPAY_RECORDS:
        expected = dict(record["label"])
        expected["raw_serial_no"] = str(expected["raw_serial_no"]).replace("ALI", "ALIX")
        alipay_xlsx_labels.append(expected)

    labels: dict[str, Any] = {
        "generated_by": "make_fixtures.py",
        "note": "全部为脱敏合成数据，禁止替换为真实账单；金额为整数分，时间为 Asia/Shanghai",
        "files": {
            "wechat.csv": {"source": "wechat", "encoding": "gbk",
                           "rows": [record["label"] for record in WECHAT_RECORDS]},
            "alipay.csv": {"source": "alipay", "encoding": "utf-8-sig",
                           "rows": [record["label"] for record in ALIPAY_RECORDS]},
            "alipay.xlsx": {"source": "alipay", "encoding": "xlsx", "rows": alipay_xlsx_labels},
            "cmb.csv": {"source": "cmb", "encoding": "gbk",
                        "rows": [record["label"] for record in CMB_RECORDS]},
            "cmb.xlsx": {"source": "cmb", "encoding": "xlsx",
                         "rows": [record["label"] for record in CMB_RECORDS]},
            "cmb.pdf": {
                "source": "cmb", "encoding": "pdf", "password": PDF_PASSWORD,
                "note": "内置最小 PDF 生成器写出的中文文本表格，pdfplumber.extract_tables() 可提取",
                "rows": [record["label"] for record in CMB_RECORDS],
            },
            "wechat_screenshot.png": {
                "source": "wechat", "encoding": "png", "size": list(png_size),
                "note": "合成截图，仅用于 OCR 上传 / 降级路径验证，不含真实账单",
                "sample_lines": [
                    "2025-12-01 08:30 示例餐饮店 午餐 -38.00",
                    "2025-12-02 12:15 示例便利店 饮料 -6.50",
                    "2025-12-03 19:00 示例电商 退款 +25.00",
                ],
            },
            "encrypted_bills.zip": {
                "source": "alipay", "encoding": "zipcrypto",
                "password": ZIP_PASSWORD, "members": [zip_member],
                "note": "传统 PKZIP ZipCrypto 加密，标准库 zipfile 可用密码解密；无第三方依赖",
                "rows": [record["label"] for record in ALIPAY_RECORDS],
            },
            "boc_statement.pdf": {
                "source": "boc", "encoding": "pdf", "password": "",
                "note": "多页中行流水：每页重复表头、日期与时间分列、---- 占位符、单元格内换行；"
                        "分类由关键词/方向口径决定，不在标注里固定",
                "rows": [
                    boc_label("2026-11-13", 160, "expense", "支付宝-用户A", "支付宝-用户A"),
                    boc_label("2026-11-09", 6000, "expense",
                              "财付通-示例科技股份有限公司", "财付通-示例科技股份有限公司"),
                    boc_label("2026-09-20", 674816, "income", "示例付款方", "示例付款方"),
                    boc_label("2026-09-20", 660000, "expense", "示例收款方", "示例收款方"),
                    boc_label("2026-10-21", 400000, "neutral", "示例用户", "本人账户互转"),
                    boc_label("2026-10-24", 220, "neutral", "支付宝", "支付宝"),
                    boc_label("2026-09-18", 3000, "expense",
                              "财付通-示例商户丙", "财付通-示例商户丙"),
                    boc_label("2026-09-17", 3000, "income",
                              "财付通-示例商户丙", "财付通-示例商户丙"),
                    boc_label("2026-09-16", 128000, "expense", "示例服务商", "示例服务商"),
                    boc_label("2026-09-15", 880, "expense", "支付宝-示例地铁", "支付宝-示例地铁"),
                    boc_label("2026-09-14", 250, "income", "中国银行", "中国银行"),
                    boc_label("2026-09-10", 674817, "income",
                              "深圳示例科技有限公司", "工资"),
                    boc_label("2026-09-09", 179064, "neutral",
                              "（特约）掌上生活还款", "（特约）掌上生活还款"),
                    boc_label("2026-09-08", 134056, "neutral",
                              "示例本人", "支付宝余额提现"),
                ],
            },
        },
    }
    (HERE / "labels.json").write_text(
        json.dumps(labels, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"fixtures 已生成：{HERE}")


if __name__ == "__main__":
    main()
