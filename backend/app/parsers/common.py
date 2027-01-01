"""解析器公共工具：编码探测、表头定位、列名别名、金额/时间/方向归一化。

所有来源解析器只负责「读文件 -> 定位表头 -> 逐列取值」，归一化规则集中在本模块，
保证微信 / 支付宝 / 招行三家口径一致（UTC+8、金额恒正、退款归 income/退款）。
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import re
import unicodedata
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterable, Sequence

from app import config
from app.schemas import Category, Direction, ErrorCode, ParseWarning, RawRow

LOGGER: logging.Logger = logging.getLogger("bill_analyzer.parsers.common")

ENCODING_CANDIDATES: tuple[str, ...] = ("utf-8-sig", "gbk", "utf-8", "gb18030", "big5", "latin-1")

# 规范化字段名 -> 可能的原始表头（NFKC + 去空白后匹配）
COLUMN_ALIASES: dict[str, tuple[str, ...]] = {
    "occurred_at": (
        "交易时间", "交易日期", "交易日", "日期", "付款时间", "交易创建时间",
        "时间", "入账时间", "账单日期", "交易发生时间", "发生时间",
    ),
    "posting_date": ("记账日期", "记账日", "入账日期", "入账日", "结算日期"),
    "amount": (
        "金额(元)", "金额（元）", "金额", "交易金额", "人民币金额", "发生金额",
        "交易额", "金额(人民币)", "金额(￥)", "交易金额(元)", "金额元",
    ),
    "direction": (
        "收/支", "收支", "收/付", "收支方向", "资金状态", "借/贷", "借贷标识",
        "方向", "收付标志", "借贷", "收入/支出",
    ),
    "merchant": (
        "交易对方", "商户名称", "商户", "对方", "交易对象", "收款方",
        "对方户名", "商户/网点", "交易场所", "对方账户名",
    ),
    "title": (
        "商品", "商品名称", "商品说明", "商品标题", "摘要", "交易摘要",
        "项目", "交易项目", "商品明细", "附言",
    ),
    "type": ("交易类型", "类型", "业务类型", "交易分类", "交易类别", "交易名称"),
    "serial": (
        "交易单号", "交易号", "流水号", "交易流水号", "订单号", "商户单号",
        "商家订单号", "凭证号", "交易订单号",
    ),
    "payment_method": (
        "支付方式", "收/付款方式", "付款方式", "账户", "卡号末四位",
        "卡号", "支付工具", "交易渠道", "付款账户",
    ),
    "note": ("备注", "备注信息", "附言", "说明", "注释"),
    "status": ("当前状态", "交易状态", "状态", "资金状态2"),
    "currency": ("交易币种", "币种", "货币", "币别"),
    "balance": ("余额", "账户余额"),
    "source_row": ("序号", "行号"),
}

# 同字段多列时的取值优先级（越靠前越优先），保证「交易日优先于记账日」等口径
FIELD_PREFERENCE: dict[str, tuple[str, ...]] = {
    "occurred_at": (
        "付款时间", "交易时间", "交易日", "交易日期", "日期", "入账时间",
        "交易创建时间", "时间", "账单日期", "交易发生时间", "发生时间",
    ),
    "amount": ("金额(元)", "金额（元）", "交易金额", "人民币金额", "金额", "发生金额"),
    "direction": ("收/支", "收支方向", "收支", "收/付", "借/贷", "资金状态", "方向"),
    "serial": ("交易单号", "交易号", "交易流水号", "流水号", "订单号", "商户单号", "商家订单号"),
    "merchant": ("交易对方", "商户名称", "商户", "交易对象", "对方", "对方账户名"),
    # 中行流水的「附言」就是交易摘要，必须优先于"回退成商户名"，
    # 否则 title 会被 build_raw_row 的 `title or merchant` 填成对方账户名。
    "title": ("附言", "商品名称", "商品", "商品说明", "交易摘要", "摘要", "项目"),
}

REFUND_KEYWORDS: tuple[str, ...] = ("退款", "退回", "已退", "退货", "冲正", "退订", "返还")
NEUTRAL_KEYWORDS: tuple[str, ...] = (
    "还款", "自动还款", "信用卡还款", "花呗还款", "借呗", "转账", "余额宝",
    "零钱通", "理财", "基金", "充值", "提现", "账户间", "互转", "余额",
    "信用购", "分期还款", "账单分期", "保证金", "解冻", "冻结",
)
REPAYMENT_KEYWORDS: tuple[str, ...] = ("还款", "分期还款", "账单分期", "借呗", "花呗还款", "自动还款")
TRANSFER_KEYWORDS: tuple[str, ...] = ("转账", "互转", "账户间", "提现", "充值", "余额宝", "零钱通")
# 银行流水里「资金搬移」类语义（还款 / 提现 / 充值 / 转账 / 本人账户互转）：
# 只是钱在自己名下挪位置，不改变收支总量。方向为**负数**（钱出去）时保持 neutral；
# 正数默认是收入（工资、奖金、别人转入），但两类例外也归 neutral/转账：
#   ① 显式打了「本人账户互转」标记的行（对方账户名 == 持卡人姓名，见
#      parsers/builtin.py 的 _normalize_boc_pdf_rows）：自己另一个银行账户转入；
#   ② 支付账户提现回卡（支付宝 / 微信钱包 → 本人银行卡），见
#      :func:`is_wallet_withdrawal`：正数摘要/类型带「提现」或对方就是钱包渠道本身。
BANK_MOVEMENT_KEYWORDS: tuple[str, ...] = ("还款", "提现", "充值", "转账", "互转", "账户间")

# 钱包类支付渠道：正数回卡时仅凭「对方账户名 == 渠道」判提现的白名单。
# 云闪付 / 银联是卡组织通道，正数入账可能是他人转账或补贴，不在此列（宁可漏判收入）。
WALLET_CHANNEL_MERCHANTS: tuple[str, ...] = ("支付宝", "财付通", "微信", "微信支付")

# 本人账户互转标记：中行流水解析时当「对方账户名 == 持卡人姓名」写进摘要（title），
# 方向判定据此把**正数转入**也判成 neutral/转账，避免把自己名下账户互转算成收入。
SELF_TRANSFER_MARKER: str = "本人账户互转"

# 支付渠道本身作为「对方账户名」时（中行流水里就是 ``支付宝`` / ``财付通`` 这几个字），
# 语义是「从银行卡充值到支付账户」，属于自己名下搬钱。注意必须**整串相等**：
# ``财付通-扫二维码付款`` 是真实消费，剥掉前缀后是「扫二维码付款」，不在表内。
PAYMENT_CHANNEL_MERCHANTS: tuple[str, ...] = ("支付宝", "财付通", "微信", "微信支付", "云闪付", "银联")

# 分类关键词表：命中即归该类，具体打分规则见 guess_category()。
# 词表按真实账单（微信 / 支付宝 / 招行）的商户名反复校准过，新增词时优先加"商户能认出来"的
# 实体词（拼多多、7-ELEVEn、具体门店名），而不是抽象的类目名。
CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    Category.DINING.value: (
        "餐", "饭", "面馆", "拉面", "拌面", "板面", "刀削面", "饸饹", "摔面", "炒饼", "烧饼",
        "油饼", "包子", "馒头", "饺", "小笼", "生煎", "粥", "汤", "火锅", "烧烤", "烤鸭", "熏鸡",
        "卤", "酱肉", "肉", "鱼", "虾", "海鲜", "贝类", "水产", "菜馆", "菜", "小吃", "早餐",
        "快餐", "零食", "干果", "水果", "果业", "鲜果", "蔬", "禽蛋", "蛋", "酸奶", "奶", "奶茶",
        "咖啡", "茶", "酒", "面包", "蛋糕", "烘焙", "食府", "食", "美食", "外卖", "凉皮", "鸭脖",
        "鸡架", "果仁", "面食", "传统面", "美团", "饿了么", "拉扎斯", "三快", "瑞幸", "luckin",
        "cotti", "库迪", "蜜雪", "茶百道", "喜茶", "霸王茶姬", "古茗", "沪上阿姨", "麦当劳",
        "肯德基", "kfc", "星巴克", "汉堡", "华莱士", "赵一鸣", "先骑后付",
    ),
    Category.TRANSPORT.value: (
        "地铁", "公交", "巴士", "客运", "交运", "交通运输", "交通投资", "高速", "通行费", "停车",
        "打车", "出租车", "出租", "网约车", "滴滴", "嘀嘀", "高德", "哈啰", "青桔", "摩拜", "单车",
        "共享", "租车", "铁路", "12306", "中铁", "火车", "高铁", "机票", "航空", "机场", "车站",
        "机动车检测", "汽车销售服务", "车务", "代驾", "年检",
    ),
    Category.FUEL.value: (
        "加油", "加油站", "石化", "石油", "中石油", "中石化", "油品", "汽油", "柴油", "能源",
    ),
    Category.SHOPPING.value: (
        "超市", "便利店", "便利", "商店", "商城", "商场", "百货", "购物", "电商", "电子商务",
        "网购", "淘宝", "天猫", "京东", "拼多多", "寻梦信息", "1688", "闲鱼", "得物", "唯品会",
        "苏宁", "快团团", "青禾优选", "丰禾优选", "折扣店", "优品", "盒马", "大润发", "家家悦",
        "7-eleven", "eleven", "众邸", "可好", "多点", "服饰", "服装", "内衣", "袜", "鞋", "日用",
        "日杂", "家居", "家具", "家电", "母婴", "玩具", "手办", "盲盒", "化妆", "洗护", "垃圾袋",
        "插座", "五金", "工具", "渔具", "钓具", "运动", "健身", "器材", "商贸",
    ),
    Category.DIGITAL.value: (
        "数码", "电子", "手机", "电脑", "笔记本", "平板", "耳机", "充电", "数据线", "电池", "配件",
        "外设", "阿里云", "云服务", "硅基流动", "加速器", "bilibili", "哔哩", "软件", "订阅",
        "域名", "服务器", "steam", "3c",
    ),
    Category.HOUSING.value: (
        "房租", "租金", "物业", "水费", "电费", "燃气", "取暖", "暖气", "供电", "水务", "住房",
        "公积金", "话费", "流量", "宽带", "电信", "中国移动", "中国联通", "通信", "公用事业",
        "酒店",
    ),
    Category.SERVICE.value: (
        "理发", "美发", "烫染", "染烫", "美容", "美甲", "护肤", "洗衣", "干洗", "洗车", "快递",
        "顺丰", "菜鸟", "寄件", "运费", "物流", "维修", "快修", "修理", "打印", "复印", "广告设计",
        "家政", "保洁", "开锁", "保养", "轮胎", "认证服务费", "技术服务", "保险",
    ),
    Category.ENTERTAINMENT.value: (
        "电影", "影票", "游戏", "网吧", "ktv", "演出", "门票", "旅游", "度假", "景区", "博物馆",
        "文创", "视频", "音乐", "会员", "直播", "剧场",
    ),
    Category.MEDICAL.value: (
        "药", "医院", "诊所", "体检", "挂号", "卫生", "医疗", "洗剂", "头皮", "门诊", "口腔",
        "牙科", "眼科", "大药房",
    ),
    Category.EDUCATION.value: (
        "书店", "课程", "学费", "培训", "考试", "教育", "文具", "图书", "学堂", "网课", "教材",
    ),
    Category.SOCIAL.value: ("发给", "红包", "亲属卡", "礼金", "随礼", "转账给", "转给"),
}

# 同长度关键词撞车时的胜出顺序：越靠前越具体，优先级越高。
CATEGORY_PRIORITY: tuple[str, ...] = (
    Category.FUEL.value,
    Category.TRANSPORT.value,
    Category.HOUSING.value,
    Category.MEDICAL.value,
    Category.EDUCATION.value,
    Category.DIGITAL.value,
    Category.SERVICE.value,
    Category.SOCIAL.value,
    Category.DINING.value,
    Category.ENTERTAINMENT.value,
    Category.SHOPPING.value,
)
_CATEGORY_ORDER: dict[str, int] = {name: index for index, name in enumerate(CATEGORY_PRIORITY)}

# 支付渠道前缀：剥掉后才能看到真商户。"拼多多支付-示例数码专营店"是数码店，
# 不剥的话"拼多多"(3 字)会压过"数码"(2 字)，被算成购物。
CHANNEL_PREFIX_RE = re.compile(
    r"^(?:财付通-|支付宝-|微信支付-|微信-|京东支付-|拼多多支付-|抖音支付-|美团支付-|银联-"
    r"|云闪付-|消费分期-|花呗-|余额宝-|qq钱包-|qq-)+",
    re.IGNORECASE,
)
# 微信转账给个人时商户名就是"人名"，没有商品信息
PERSON_NAME_RE = re.compile(r"^[\u4e00-\u9fa5·]{2,4}$")

SUMMARY_MARKERS: tuple[str, ...] = ("合计", "共计", "总计", "小计", "以上", "共 ", "笔交易", "账单说明")


class ParseError(Exception):
    """单文件解析失败（携带业务错误码与可读原因）。"""

    def __init__(self, code: int, reason: str, file_name: str = "") -> None:
        self.code: int = int(code)
        self.reason: str = str(reason)
        self.file_name: str = str(file_name)
        super().__init__(self.reason)


def clean_text(value: Any) -> str:
    """把任意单元格值清洗为可比较文本。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    text = str(value).replace("\ufeff", "").replace("\u00a0", " ").strip()
    return text


def norm_header(cell: Any) -> str:
    """表头归一化：NFKC + 去空白 + 小写。"""
    text = unicodedata.normalize("NFKC", clean_text(cell))
    return re.sub(r"\s+", "", text).lower()


_ALIAS_LOOKUP: dict[str, str] = {}
# 先声明者优先：「附言」同时是 merchant 之外的 title 与 note 别名，
# 用 first-wins 让 title 拿到它（dict comprehension 的 last-wins 会落到 note 上）。
for _field, _aliases in COLUMN_ALIASES.items():
    for _alias in _aliases:
        _ALIAS_LOOKUP.setdefault(norm_header(_alias), _field)


def alias_to_field(cell: Any) -> str:
    """把原始表头映射为规范字段名；无法识别返回空串。"""
    return _ALIAS_LOOKUP.get(norm_header(cell), "")


def probe_encoding(raw: bytes) -> str:
    """探测字节编码，优先 utf-8-sig，其次 GBK（微信导出常见）。"""
    for encoding in ENCODING_CANDIDATES:
        try:
            raw.decode(encoding)
            return encoding
        except UnicodeDecodeError:
            continue
    return "utf-8"


def decode_bytes(raw: bytes, encoding: str | None = None) -> tuple[str, str]:
    """把字节解码为文本，返回 ``(text, encoding)``。"""
    chosen = encoding or probe_encoding(raw)
    try:
        return raw.decode(chosen), chosen
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), "utf-8(replace)"


def peek_text(raw: bytes, limit: int = 8192) -> str:
    """只读文件头部若干字节用于来源识别，忽略截断点产生的坏字节。"""
    encoding = probe_encoding(raw[:limit])
    return raw[:limit].decode(encoding, errors="ignore")


def sha256_bytes(raw: bytes) -> str:
    """计算文件 SHA-256 十六进制摘要。"""
    return hashlib.sha256(raw).hexdigest()


def read_delimited_rows(path: Path, encoding: str | None = None) -> tuple[list[list[str]], str]:
    """读取 CSV / 文本表格，返回 ``(rows, encoding)``。"""
    raw = Path(path).read_bytes()
    text, chosen = decode_bytes(raw, encoding)
    delimiter = "\t" if text.count("\t") > text.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [[clean_text(cell) for cell in row] for row in reader]
    return rows, chosen


def read_xlsx_rows(path: Path) -> list[list[str]]:
    """以只读模式读取 XLSX 首个工作表（openpyxl 按需导入）。"""
    try:
        import openpyxl
    except ImportError as exc:  # pragma: no cover
        raise ParseError(2002, "缺少 openpyxl，无法解析 XLSX 文件") from exc
    try:
        workbook = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    except Exception as exc:
        raise ParseError(2002, f"XLSX 打开失败：{exc}") from exc
    try:
        sheet = workbook.worksheets[0]
        rows: list[list[str]] = []
        for row in sheet.iter_rows(values_only=True):
            rows.append([clean_text(cell) for cell in row])
        return rows
    finally:
        workbook.close()


try:  # pdfminer 随 pdfplumber 一起安装；缺失时降级为"不区分口令错误"
    from pdfminer.pdfdocument import PDFPasswordIncorrect as _PDFPasswordIncorrect
except ImportError:  # pragma: no cover - 只有裁剪安装才会走到

    class _PDFPasswordIncorrect(Exception):  # type: ignore[no-redef]
        """占位异常：没有 pdfminer 时永远不会被真正抛出。"""


def _is_password_error(exc: BaseException) -> bool:
    """判断异常是否为「PDF 需要打开口令 / 口令错误」。

    pdfplumber 0.11 会把 pdfminer 的异常包一层 ``PdfminerException``，
    真正的 ``PDFPasswordIncorrect`` 藏在 ``args`` / ``__context__`` 里，
    所以这里沿异常链找一遍，而不是只比对最外层类型。
    """
    pending: list[BaseException] = [exc]
    visited = 0
    while pending and visited < 8:
        current = pending.pop()
        visited += 1
        if isinstance(current, _PDFPasswordIncorrect):
            return True
        if current.__cause__ is not None:
            pending.append(current.__cause__)
        if current.__context__ is not None:
            pending.append(current.__context__)
        pending.extend(item for item in current.args if isinstance(item, BaseException))
    return False


def read_pdf_rows(path: Path, password: str = "") -> list[list[str]]:
    """提取 PDF 文本表格（pdfplumber 按需导入，支持密码）。

    口令错误 / 缺失与「解析失败」分开报：前者抛 2004（换密码本候选重试），
    后者抛 2002（改走 CSV/XLSX 或 OCR）。否则用户只会看到"解析失败"，
    根本不知道附件 encrypted。
    """
    try:
        import pdfplumber
    except ImportError as exc:  # pragma: no cover
        raise ParseError(2002, "缺少 pdfplumber，无法解析 PDF 文本表格") from exc
    rows: list[list[str]] = []
    try:
        with pdfplumber.open(str(path), password=password or "") as pdf:
            for page in pdf.pages:
                for table in page.extract_tables() or []:
                    for row in table:
                        rows.append([clean_text(cell) for cell in row])
            if not rows:
                for page in pdf.pages:
                    for line in (page.extract_text() or "").splitlines():
                        cells = [clean_text(part) for part in re.split(r"\s{2,}", line.strip()) if part.strip()]
                        if cells:
                            rows.append(cells)
    except ParseError:
        raise
    except Exception as exc:
        if _is_password_error(exc):
            raise ParseError(
                int(ErrorCode.ENCRYPTED_PASSWORD_REQUIRED),
                "PDF 已加密，需要正确的打开口令",
            ) from exc
        raise ParseError(2002, f"PDF 解析失败：{exc}") from exc
    if not rows:
        raise ParseError(2002, "PDF 未提取到任何文本表格（可能为扫描件，需走 OCR 通道）")
    return rows


def header_map(header_row: Sequence[Any]) -> dict[str, int]:
    """把表头行映射为 ``{规范字段: 列下标}``，同字段多列时按优先级取一列。"""
    candidates: dict[str, list[int]] = {}
    for index, cell in enumerate(header_row):
        field = alias_to_field(cell)
        if field:
            candidates.setdefault(field, []).append(index)
    result: dict[str, int] = {}
    normalized_cells = [norm_header(cell) for cell in header_row]
    for field, indexes in candidates.items():
        chosen = indexes[0]
        for preferred in FIELD_PREFERENCE.get(field, ()):
            target = norm_header(preferred)
            match = next((idx for idx in indexes if normalized_cells[idx] == target), None)
            if match is not None:
                chosen = match
                break
        result[field] = chosen
    return result


def find_header_row(rows: Sequence[Sequence[Any]], required: Sequence[str], max_scan: int = 40) -> int:
    """在前 ``max_scan`` 行中定位包含全部必需字段的表头行下标。"""
    for index, row in enumerate(rows[:max_scan]):
        fields = {alias_to_field(cell) for cell in row}
        if all(field in fields for field in required):
            return index
    raise ParseError(2002, f"未定位到表头行，缺少关键列：{', '.join(required)}")


def cell_value(row: Sequence[Any], mapping: dict[str, int], field: str, default: str = "") -> str:
    """按规范字段安全取值。"""
    index = mapping.get(field)
    if index is None or index >= len(row):
        return default
    value = clean_text(row[index])
    return value if value else default


def to_cents(value: Any) -> int:
    """金额字符串 -> 整数分（ROUND_HALF_UP，恒取绝对值）。

    支持 ``¥38.00`` / ``1,234.56`` / ``-38.00`` / ``+12.3`` / ``38元`` 等写法。
    """
    text = unicodedata.normalize("NFKC", clean_text(value))
    text = re.sub(r"[¥￥元,\s，]", "", text).strip()
    if not text or text in {"-", "--", "—", "/", "N/A", "n/a"}:
        raise ValueError(f"金额为空或非法：{value!r}")
    if text[0] in "+-":
        text = text[1:]
    try:
        amount = Decimal(text).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"金额无法解析：{value!r}") from exc
    return abs(int(amount * 100))


_TIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S.%f",
    "%Y/%m/%d %H:%M:%S.%f",
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%Y.%m.%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y.%m.%d",
    "%Y%m%d",
    "%Y年%m月%d日 %H:%M:%S",
    "%Y年%m月%d日",
)


def to_time_triplet(value: Any) -> dict[str, Any]:
    """时间字符串 -> 三列口径（UTC+8）。

    Returns:
        ``{"occurred_at": ISO8601+08:00, "occurred_ts": epoch秒, "occurred_date": YYYY-MM-DD}``
    """
    text = unicodedata.normalize("NFKC", clean_text(value)).strip()
    if not text:
        raise ValueError("交易时间为空")
    parsed: datetime | None = None
    for fmt in _TIME_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError(f"交易时间格式无法识别：{value!r}")
    aware = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=config.LOCAL_TZ)
    return {
        "occurred_at": aware.isoformat(timespec="seconds"),
        "occurred_ts": int(aware.timestamp()),
        "occurred_date": aware.strftime("%Y-%m-%d"),
    }


def strip_channel_prefix(name: str) -> str:
    """剥掉"财付通-""支付宝-""消费分期-"这类渠道前缀，露出真正的商户名。

    多层前缀会反复剥（"消费分期-京东支付-京东商城" -> "京东商城"）；
    全剥空时退回原名，避免把纯渠道名变成空串。
    """
    original = (name or "").strip()
    current = original
    for _ in range(4):
        stripped = CHANNEL_PREFIX_RE.sub("", current).strip()
        if stripped == current or not stripped:
            break
        current = stripped
    return current or original


def _match_keywords(blob: str) -> str:
    """在文本里找最具体的关键词：命中最长者胜，同长按 CATEGORY_PRIORITY。"""
    best = ""
    best_len = 0
    for category, keywords in CATEGORY_KEYWORDS.items():
        for keyword in keywords:
            if keyword not in blob:
                continue
            if len(keyword) > best_len or (
                len(keyword) == best_len
                and _CATEGORY_ORDER.get(category, 99) < _CATEGORY_ORDER.get(best, 99)
            ):
                best, best_len = category, len(keyword)
    return best


def guess_category(merchant: str, title: str) -> str:
    """基于商户 / 标题的兜底分类（规则表命中时由 Normalizer 覆盖）。

    三轮判定，逐轮放宽：

    1. 剥掉渠道前缀后的「商户 + 摘要」，按**最长命中**取胜。最长优先是为了让
       "渔具店"归购物而不是被"鱼"拖进餐饮、"数码专营店"归数码而不是被"拼多多"拖进购物。
    2. 完整商户名兜底。平台名本身就是线索——"拼多多平台商户""淘宝闪购"摘要里没有品类词。
    3. 转账特征兜底。微信转给个人时摘要就是 "/"，商户名是 2~4 个汉字的人名，
       这类归"人情往来"，不再堆进"其他"。
    """
    core = strip_channel_prefix(merchant)
    hit = _match_keywords(f"{core} {strip_channel_prefix(title)}".lower())
    if hit:
        return hit
    hit = _match_keywords(f"{merchant} {title}".lower())
    if hit:
        return hit
    if str(title).strip() in ("", "/"):
        return Category.SOCIAL.value
    if core == strip_channel_prefix(title) and PERSON_NAME_RE.match(core):
        return Category.SOCIAL.value
    return Category.OTHER.value


def _keyword_direction(
    raw_direction: str,
    type_text: str,
    title: str,
    merchant: str,
    blob: str,
) -> tuple[str, str]:
    """按渠道关键词 / 原始收支部件判定 ``(direction, category)``（退款另行短路）。"""
    if any(keyword in blob for keyword in NEUTRAL_KEYWORDS):
        if any(keyword in blob for keyword in REPAYMENT_KEYWORDS):
            return Direction.NEUTRAL.value, Category.REPAYMENT.value
        if any(keyword in blob for keyword in TRANSFER_KEYWORDS):
            return Direction.NEUTRAL.value, Category.TRANSFER.value
        return Direction.NEUTRAL.value, Category.OTHER.value
    if "不计收支" in raw_direction or "中性" in raw_direction or raw_direction.strip() in ("0", "/"):
        return Direction.NEUTRAL.value, Category.OTHER.value
    if "收入" in raw_direction or raw_direction.strip() in ("收", "贷", "进", "+", "income"):
        return Direction.INCOME.value, Category.INCOME.value
    return Direction.EXPENSE.value, guess_category(merchant, title)


def classify_direction(
    raw_direction: str = "",
    type_text: str = "",
    title: str = "",
    merchant: str = "",
    *,
    amount_raw: str = "",
    bank_statement_symbol: bool = False,
) -> tuple[str, str, bool]:
    """判定统一收支方向与分类。

    Args:
        raw_direction: 原始「收/支」字段文本。
        type_text: 交易类型 / 交易名称。
        title: 交易摘要。
        merchant: 交易对方。
        amount_raw: 金额原文（含 ``-``/``+`` 符号）；银行流水口径需要它判断符号。
        bank_statement_symbol: **银行流水口径**（目前仅中国银行传 True）：
            金额符号优先级高于「跨行转账」这类渠道词，此时 ``amount_raw`` 必须给出。
            该口径与 :func:`build_raw_row` 共用同一实现，保证两个入口的判定口径一致。

    Returns:
        ``(direction, category, is_refund)``；退款归 ``income/退款``，
        还款 / 转账归 ``neutral``，本人账户互转（含正数转入）归 ``neutral/转账``，
        其余按原始收/支字段与关键词分类。
    """
    blob = f"{raw_direction} {type_text} {title} {merchant}".lower()
    if any(keyword in blob for keyword in REFUND_KEYWORDS):
        return Direction.INCOME.value, Category.REFUND.value, True
    direction, category = _keyword_direction(raw_direction, type_text, title, merchant, blob)
    if bank_statement_symbol and str(amount_raw).strip():
        direction, category = _bank_statement_direction(
            direction, category, amount_raw, type_text, title, merchant
        )
    return direction, category, False


def looks_like_summary(row: Sequence[Any]) -> bool:
    """判断是否为合计 / 说明类非交易行。"""
    text = " ".join(clean_text(cell) for cell in row)
    if not text.strip():
        return True
    return any(marker in text for marker in SUMMARY_MARKERS) and len([c for c in row if clean_text(c)]) <= 3


def _is_payment_channel_merchant(merchant: str) -> bool:
    """``merchant`` 剥掉渠道前缀后，是否**恰好**就是支付渠道本身。

    中行流水把「从借记卡充值到支付账户」记成 ``对方账户名 = 支付宝`` /
    ``财付通``，而 ``财付通-扫二维码付款``、``支付宝-示例丁`` 都是真实消费。
    两者只能靠整串相等区分，用「包含」会把全部扫码消费一起吞掉。
    """
    return strip_channel_prefix(str(merchant or "")).strip() in PAYMENT_CHANNEL_MERCHANTS


def _is_wallet_channel_merchant(merchant: str) -> bool:
    """``merchant`` 剥掉渠道前缀后是否恰好是钱包类支付渠道（支付宝 / 财付通 / 微信）。"""
    return strip_channel_prefix(str(merchant or "")).strip() in WALLET_CHANNEL_MERCHANTS


def is_wallet_withdrawal(merchant: str, *texts: str) -> bool:
    """是否属于「支付账户提现回卡」（本人支付宝 / 微信钱包 → 本人银行卡）。

    命中任一条件：对方账户名就是钱包渠道本身（``支付宝`` / ``财付通`` …），
    或交易类型 / 摘要中出现「提现」（如「支付宝余额提现」「网上快捷提现」）。
    银行流水里这类行金额是**正数**，但只是把自家支付账户的钱搬回银行卡，
    不是收入；负数方向（卡 → 支付账户充值）早已由 ``_is_payment_channel_merchant`` 判 neutral。
    注意不能按「包含支付宝/微信」判：``支付宝-示例地铁`` 是真实消费。
    """
    movement = " ".join(str(part or "") for part in (*texts, merchant))
    return _is_wallet_channel_merchant(merchant) or "提现" in movement


def _bank_statement_direction(
    direction: str,
    category: str,
    amount_raw: str,
    type_text: str,
    title: str,
    merchant: str,
) -> tuple[str, str]:
    """银行流水（中国银行）的方向判定：本人互转标记 / 支付账户提现 > 金额符号 > 渠道词 > 对方是否支付渠道。

    规则优先级：

    0. **带「本人账户互转」标记 = 本人名下银行账户互转**：不论金额正负都归
       ``neutral/转账``；标记由解析预处理在 ``对方账户名 == 持卡人姓名`` 时写入，
       不能只靠人名或「转账」关键词猜（会把工资 / 跨行转账收入吞掉）；
    1. **正数（不带 ``-``）= 收入**（工资 / 月薪 / 奖金 / 他人转入），**除非**是
       支付账户提现回卡：对方账户名就是钱包渠道本身（``支付宝`` / ``财付通`` …）
       或交易类型 / 摘要里带「提现」（支付宝余额提现 / 微信零钱提现 / 网上快捷提现）
       → ``neutral/转账``。人民币在自己支付宝 / 微信钱包与银行卡之间搬动，不是收入；
    2. **负数且语义是资金搬移**（还款 / 提现 / 充值 / 转账 / 本人账户互转）= 保持
       ``neutral``：钱只是在自己名下换了位置，计进支出会虚增消费；
    3. **负数且对方账户就是支付渠道本身**（``支付宝`` / ``财付通`` 等）= 从卡里
       充值到支付账户，同样算资金搬移 -> ``neutral/转账``；
    4. **其余负数 = 支出**，分类走 :func:`guess_category`。

    Returns:
        ``(direction, category)``；退款行不会走到这里（调用方已用 ``is_refund`` 短路）。
    """
    movement = f"{type_text} {title} {merchant}"
    if SELF_TRANSFER_MARKER in movement:
        return Direction.NEUTRAL.value, Category.TRANSFER.value
    sign_text = unicodedata.normalize("NFKC", amount_raw).strip()
    if not sign_text.startswith("-"):
        if is_wallet_withdrawal(merchant, type_text, title):
            return Direction.NEUTRAL.value, Category.TRANSFER.value
        return Direction.INCOME.value, Category.INCOME.value
    if direction == Direction.NEUTRAL.value:
        if any(keyword in movement for keyword in BANK_MOVEMENT_KEYWORDS):
            return Direction.NEUTRAL.value, category
    # 支付渠道充值：流水里交易类型是「网上快捷支付」、附言被占位符吃掉，
    # 只靠关键词永远命不中，但对方账户名是渠道本身，语义确定是资金搬移。
    if _is_payment_channel_merchant(merchant):
        return Direction.NEUTRAL.value, Category.TRANSFER.value
    return Direction.EXPENSE.value, guess_category(merchant, title)


def build_raw_row(
    source: str,
    row_no: int,
    mapping: dict[str, int],
    row: Sequence[Any],
    *,
    direction_hint: str = "",
    category_hint: str = "",
    amount_sign_means_direction: bool = False,
    unsigned_means_income: bool = False,
    bank_statement_symbol: bool = False,
    header_row: Sequence[Any] | None = None,
) -> RawRow:
    """从一行原始表格构造 :class:`RawRow`（解析器共用的核心归一化逻辑）。

    Args:
        amount_sign_means_direction: 金额自带 ``-``/``+`` 表示收支时置 True。
        unsigned_means_income: 金额列**没有符号就是收入**（中国银行流水口径：
            银行账户流水只用 ``-`` 表示支出）。仅在 ``amount_sign_means_direction``
            同时为 True 且金额确实不带符号时生效。
        bank_statement_symbol: **银行流水口径**（目前仅中国银行传 True）：金额符号的
            优先级高于「跨行转账」这类渠道词。正数一律 ``income``（例外：带
            「本人账户互转」标记的行，以及支付账户提现回卡——对方是钱包渠道或
            摘要/类型带「提现」——均 ``neutral/转账``）；负数若语义是
            还款 / 提现 / 充值 / 转账（钱在自己名下搬位置）保持 ``neutral``，
            其余按 ``expense`` 处理。退款始终 ``income/退款``。
    """
    occurred_raw = cell_value(row, mapping, "occurred_at")
    amount_raw = cell_value(row, mapping, "amount")
    merchant = cell_value(row, mapping, "merchant") or cell_value(row, mapping, "title")
    title = cell_value(row, mapping, "title") or merchant
    type_text = cell_value(row, mapping, "type")
    raw_direction = direction_hint or cell_value(row, mapping, "direction")
    serial = cell_value(row, mapping, "serial") or None
    note = cell_value(row, mapping, "note")

    if not occurred_raw:
        raise ValueError(f"第 {row_no} 行缺少交易时间")
    if not amount_raw:
        raise ValueError(f"第 {row_no} 行缺少金额")

    triplet = to_time_triplet(occurred_raw)
    amount_cent = to_cents(amount_raw)
    # 银行流水口径：符号的优先级高于「跨行转账」这类**渠道词**。
    # 中行的「跨行转账」只是转账渠道，工资 / 奖金 / 别人转入都挂在它下面，
    # 一律按文本里的「转账」判 neutral 会把真实收入全部吞掉。
    # 例外：本人账户互转（正负双向）由 classify_direction 按标记判 neutral/转账，
    # 该口径收在 classify_direction 里，外部脚本直接调它也能得到同样的结论。
    use_bank_symbol = bool(bank_statement_symbol and amount_sign_means_direction)
    direction, category, is_refund = classify_direction(
        raw_direction,
        type_text,
        title,
        merchant,
        amount_raw=amount_raw,
        bank_statement_symbol=use_bank_symbol,
    )

    # 其他来源沿用旧口径：正负号只做「纠正」，不推翻 neutral（转账 / 还款）
    if amount_sign_means_direction and not is_refund and not use_bank_symbol and direction != Direction.NEUTRAL.value:
        sign_text = unicodedata.normalize("NFKC", amount_raw).strip()
        if sign_text.startswith("-"):
            if direction == Direction.INCOME.value:
                direction = Direction.EXPENSE.value
                category = guess_category(merchant, title)
        elif sign_text.startswith("+"):
            if direction == Direction.EXPENSE.value:
                direction = Direction.INCOME.value
                category = Category.INCOME.value
        elif unsigned_means_income and direction == Direction.EXPENSE.value:
            # 中国银行流水：支出才有「-」，收入是裸金额（不是漏了符号）
            direction = Direction.INCOME.value
            category = Category.INCOME.value
    if category_hint and category == Category.OTHER.value:
        category = category_hint

    payload: dict[str, Any] = {
        "header": {str(index): clean_text(cell) for index, cell in enumerate(row)},
        "fields": {
            "occurred_at_raw": occurred_raw,
            "amount_raw": amount_raw,
            "direction_raw": raw_direction,
            "posting_date": cell_value(row, mapping, "posting_date"),
            "currency": cell_value(row, mapping, "currency"),
            "status": cell_value(row, mapping, "status"),
            "type": type_text,
        },
        "is_refund": is_refund,
    }
    if header_row is not None:
        payload["columns"] = {
            clean_text(name): clean_text(row[index])
            for index, name in enumerate(header_row)
            if clean_text(name) and index < len(row)
        }
    return RawRow(
        source_row_no=row_no,
        occurred_at=str(triplet["occurred_at"]),
        occurred_ts=int(triplet["occurred_ts"]),
        occurred_date=str(triplet["occurred_date"]),
        amount_cent=amount_cent,
        direction=direction,
        merchant=merchant,
        title=title,
        source=source,
        payment_method=cell_value(row, mapping, "payment_method"),
        raw_serial_no=serial,
        category=category,
        note=note,
        raw_payload=payload,
        original_direction=raw_direction,
        original_amount_signed=amount_raw,
        occurred_at_raw=occurred_raw,
    )


_NOISE_WORDS: tuple[str, ...] = (
    "支付", "付款", "商户", "有限公司", "有限责任公司", "消费", "交易",
    "有限", "公司", "旗舰店", "门店", "收款方", "收款", "店铺", "账单",
)


def norm(text: Any) -> str:
    """文本归一化（重复检测相似度打分用，§3.4.3 ``norm()``）。

    全角转半角（NFKC）→ 小写 → 去空白与标点 → 去「支付/付款/商户/消费/交易」等
    噪声词。中文字符属于 ``\\w``，因此不会被标点过滤误删。
    """
    raw = unicodedata.normalize("NFKC", clean_text(text)).lower()
    stripped = re.sub(r"[\s\W_]+", "", raw)
    for word in _NOISE_WORDS:
        stripped = stripped.replace(word, "")
    return stripped


def warn(row_no: int | None, message: str, code: str = "WARN") -> ParseWarning:
    """构造解析告警。"""
    return ParseWarning(row_no=row_no, code=code, message=message)


def row_to_payload_json(row: RawRow) -> str:
    """把原始行载荷序列化为数据库文本。"""
    return json.dumps(row.raw_payload, ensure_ascii=False, default=str)


def rows_from_iterable(values: Iterable[Sequence[Any]]) -> list[list[str]]:
    """把任意二维可迭代对象转为字符串矩阵。"""
    return [[clean_text(cell) for cell in row] for row in values]
