"""Read audited profit figures and growth bounds from forecast and earnings notices."""

from __future__ import annotations

import re
import unicodedata
from decimal import Decimal as D

from market_ladder.feeds.market import decimal
from market_ladder.review.lhb import risk_evidence

ATTRIBUTION = r"归属于(?:上市公司|母公司|公司)(?:普通)?(?:股东|所有者)的?"
PARENT = rf"{ATTRIBUTION}净利润|归母净利(?:润)?"
DEDUCT = r"扣除非经常性损益(?:后)?的?"
ADJUSTED = (rf"{DEDUCT}(?:归母|{ATTRIBUTION})?净利润|{ATTRIBUTION}{DEDUCT}净利润"
            r"|扣非(?:后的?)?(?:归母)?净利(?:润)?")
METRIC = re.compile(rf"(?P<adjusted>{ADJUSTED})|(?P<parent>{PARENT})")
END = re.compile(r"基本每股收益|稀释每股收益|营业收入|利润总额|加权平均净资产收益率|每股净资产")
NUM = r"[+\-−－]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
SEP = r"(?:至|到|[-~～—–－])"
MONEY = r"(?:亿元|亿人民币|万元|万人民币|人民币元|元)"
SCALE = {"亿元":100_000_000, "亿人民币":100_000_000, "万元":10_000, "万人民币":10_000, "人民币元":1, "元":1}
MONEY_VALUE = re.compile(rf"({NUM})({MONEY})?{SEP}({NUM})({MONEY})|({NUM})({MONEY})")
GROWTH = re.compile(r"(?:同比|(?:与|比|较)上年同期(?:相比)?|上年同期相比)(?:同向)?(?:增长|上升|增加|提高)(?:幅度)?")
PERCENT = re.compile(rf"({NUM})%?{SEP}({NUM})%|({NUM})%")
TABLE_HEADER = re.compile(r"(?:本报告期|本期|本年度|本会计年度).{0,45}?(?:上年同期|上年度)")
TABLE_CHANGE = re.compile(r"增减变动|增减幅度|增减率|变动幅度|增减\(")
TABLE_END = re.compile(r"[二三四五]、(?:与|会计|业绩|其他|说明)|与会计师事务所沟通情况")
TABLE_UNIT = re.compile(rf"单位[:：](?:人民币)?({MONEY})")
TABLE_VALUE = re.compile(rf"\s*[:：]?\s*(亏损|盈利)?\s*[:：]?\s*({NUM})(?:\s*{SEP}\s*({NUM}))?"
                         r"(?=\s|$|比上年|较上年|同比)")
TABLE_RATE = re.compile(rf"\s+({NUM})(?:\s*%)?(?=\s|$)")
UNCERTAIN_LOWER = re.compile(r"最高|至多|不高于|不超过|小于|低于")
PRIOR = re.compile(r"(?:比|较|与)?(?:去年同期|上年同期|上年度|前次|原预计)")


def quantity(number):
    return decimal(number.replace(",", "").replace("−", "-").replace("－", "-"))


def lower_amount(section):
    match = MONEY_VALUE.search(section[:115])
    if not match:
        return None
    prefix = section[:match.start()]
    if (match.start() > 38 or UNCERTAIN_LOWER.search(prefix) or PRIOR.search(prefix)
            or re.search(r"影响|主要|导致|原因|增加|减少|变动", prefix)):
        return None
    if match[5]:
        values = [(match[5], match[6])]
    else:
        values = [(match[1], match[2] or match[4]), (match[3], match[4])]
    result = [quantity(raw) * SCALE[unit] for raw, unit in values]
    if re.search(r"亏损|为负|减亏", prefix) and not re.search(r"扭亏为盈|由亏转盈", prefix):
        return -max(map(abs, result))
    return min(result)


def growth_floor(section):
    for heading in GROWTH.finditer(section):
        match = PERCENT.search(section[heading.end():heading.end()+65])
        if not match:
            continue
        qualifier = section[heading.end():heading.end()+match.start()]
        if match.start() > 19 or UNCERTAIN_LOWER.search(qualifier) or re.search("由|下降|减少|扣非|净利润", qualifier):
            continue
        return min(quantity(match[1]), quantity(match[2])) if match[1] else quantity(match[3])
    return None


def table_row(tail, section, scale, has_change_column):
    current = TABLE_VALUE.match(tail)
    if not current:
        return None
    bounds = [quantity(number) for number in (current[2], current[3]) if number is not None]
    profit = -max(map(abs, bounds)) if current[1] == "亏损" else min(bounds)
    rest = tail[current.end():]
    prior = TABLE_VALUE.match(rest)
    rate = growth_floor(section)
    previous = None
    if prior and prior[3] is None:
        previous = quantity(prior[2])
        if prior[1] == "亏损":
            previous = -abs(previous)
        # A bare third column in a 快报 is accepted only if it agrees with the published amounts.
        if rate is None and has_change_column and previous > 0 and len(bounds) == 1:
            change = TABLE_RATE.match(rest[prior.end():])
            if change:
                reported = quantity(change[1])
                if abs((profit / previous - 1) * 100 - reported) <= D("0.5"):
                    rate = reported
    return profit * scale, rate, previous is not None and previous < 0


def first_disclosure(title, text):
    """Evidence for a large positive first disclosure, with a separate turnaround path."""
    raw = unicodedata.normalize("NFKC", text)
    positions = [i for i, char in enumerate(raw) if not char.isspace()]
    body = "".join(raw[i] for i in positions)
    if re.search(r"修正|更正|补充|下修|下调", title) or re.search(r"(?:前次|原)业绩预告(?:区间|情况)|本次(?:上调|修正)", body):
        return None
    sections = {"parent": [], "adjusted": []}
    matches = list(METRIC.finditer(body))
    header = TABLE_HEADER.search(body[:1400])
    units = list(TABLE_UNIT.finditer(body[:header.start()])) if header else []
    table = header if units else None
    end_table = TABLE_END.search(body, table.end()) if table else None
    for i, heading in enumerate(matches):
        end = matches[i+1].start() if i + 1 < len(matches) else len(body)
        if table:
            if heading.start() < table.end() or (end_table and heading.start() >= end_table.start()):
                continue
            if sections[heading.lastgroup]:
                continue
            if end_table:
                end = min(end, end_table.start())
        section = END.split(body[heading.end():min(end, heading.end()+220)], maxsplit=1)[0]
        values = None
        if table:
            # Locate wrapped PDF labels in compact text, then inspect raw cell separators.
            first = positions[heading.end()-1]+1
            boundary = heading.end()+len(section)
            after = positions[boundary] if boundary < len(positions) else len(raw)
            values = table_row(raw[first:after], section, SCALE[units[-1][1]],
                               bool(TABLE_CHANGE.search(body[table.end():heading.start()])))
        if not values and (amount := lower_amount(section)) is not None:
            values = (amount, growth_floor(section), bool(re.search(r"(?:上年同期|去年同期)(?:为|[:：])?亏损", section)))
        if values:
            sections[heading.lastgroup].append(values)
    # Positive data for both metrics must be present. Conflicting values fail closed.
    parent, adjusted = sections["parent"], sections["adjusted"]
    if not parent or not adjusted or min(item[0] for item in parent+adjusted) <= 0:
        return None
    profit = min(item[0] for item in parent)
    adjusted_profit = min(item[0] for item in adjusted)
    growth = min((item[1] for item in parent if item[1] is not None), default=None)
    if growth is not None and growth >= 50 and profit >= 30_000_000:
        return {"profitFloor": int(profit), "adjustedProfitFloor": int(adjusted_profit), "yoyFloor": float(growth),
                "note": f"首次披露归母净利下限 {profit/10000:,.0f} 万元，扣非为正，同比增幅下限 {growth:g}%"}
    turn_title = re.search("扭亏为盈|由亏转盈", title) and not re.search("未能|不能|无法|未实现", title)
    turn_body = re.search(r"(?:预计|实现|实现了)(?:将)?(?:扭亏为盈|由亏转盈)|(?:上年|去年)同期为亏损.{0,35}本期盈利", body)
    reported_turn = any(item[2] for item in parent)
    if profit >= 50_000_000 and (turn_title or turn_body or reported_turn):
        return {"profitFloor": int(profit), "adjustedProfitFloor": int(adjusted_profit), "turnaround": True,
                "note": f"首次披露扭亏为盈，归母净利下限 {profit/10000:,.0f} 万元，扣非为正"}
    return None


NEGATIVE = re.compile("下修|下调|预亏|预减|预计亏损|续亏|传闻|不实|辟谣|流标|废标|解除合同|终止合同|取消中标|拟终止|不再实施")
NON_COMMITTAL = re.compile("框架|意向书|意向协议|备忘录|尚未签订|不构成(?:重大|实质)|进展公告|进度公告|中标候选人|预中标|预成交")
NUMBER = r"[+-]?[0-9][0-9,]*(?:\.[0-9]+)?"
UNIT = r"亿(?:人民币|美元|欧元|港元|元)|万(?:人民币|美元|欧元|港元|元)|人民币元|美元|欧元|港元|元"
AMOUNT = re.compile(rf"(?<![0-9.,-])({NUMBER})({UNIT})")
MONEY_RANGE = re.compile(rf"({NUMBER})({UNIT})?(?:至|[~～—–－-])({NUMBER})({UNIT})")
AMOUNT_SCALE = {"亿元": 100_000_000, "亿人民币": 100_000_000, "万元": 10_000,
                "万人民币": 10_000, "人民币元": 1, "元": 1}
FX = {"美元": D("6.8"), "欧元": D("7.3"), "港元": D(".85")}
PROCEDURAL = re.compile(r"法律意见书|独立财务顾问|评估报告|审计报告|审核问询函的回复|董事会决议|核查意见|方案摘要")
ORDER = "重大合同或中标"
CONTROL_TAKE = "并购或控制权取得"
ASSET_SALE = "资产重估或转让增利"
CONTROL = re.compile(r"(控制权|实际控制人|实控人).{0,20}(变更|调整|划转|取得)|(?:筹划|重大资产|并购)重组")
REGULATORY = re.compile(r"问询函|监管工作函|关注函|警示函")
TERMINATED = re.compile(r"终止(?:筹划|推进|实施)?.{0,12}(?:重组|收购|合同)|取消中标|解除合同|终止合同")
AMOUNT_LABEL = (r"合同(?:总)?(?:金额|价款|总价)|订单(?:总)?金额|采购(?:总)?金额|中标(?:总)?(?:金额|价)"
                r"|签约(?:合同)?(?:金额|价)|标的(?:总)?金额|交易(?:总)?金额|预计(?:合同|订单)?金额"
                r"|含税(?:总)?金额|(?:合同|订单|采购)(?:的)?(?:总)?(?:价税合计|总金额|价款)"
                r"|(?:采购)?订单(?:含税)?(?:总价|价款)|合同总额|签约总额|总价款")
RISK = re.compile(r"立案(?:调查|告知)?|退市风险|诉讼|仲裁|宣判|判赔|赔偿风险|大额赔偿|资产冻结|诈骗案|股东大额减持")
NO_RISK = re.compile(r"(?:未收到|不存在|不涉及|不构成|未被|无|未触及|未发生)(?:任何|相关|重大|公司)*(?:(?:诉讼|仲裁|立案调查|资产冻结)[、或和/])*$")
ENGINEERING = re.compile(r"环保|污水|供水|排水|水务|再生水|市政|PPP|基建|施工|特许经营")
CLOSE_CONTROL = re.compile(r"(?:已|正式)(?:办理|完成).{0,16}(?:过户|交割)|(?:过户|交割).{0,10}已(?:办理|完成)|(?:控制权|实际控制人)(?:已|正式)(?:发生)?变更")


def announcement_kind(title):
    if NEGATIVE.search(title) or PROCEDURAL.search(title):
        return None
    if re.search(r"业绩(?:预告|快报|预增)", title):
        return "业绩超预期"
    if re.search(r"股东.*(?:股份|股权)|股份.*权益变动", title) and re.search(r"控股股东|实际控制人|权益变动", title) and re.search(r"协议转让|转让股份", title):
        return CONTROL_TAKE
    if re.search(r"(?:资产|股权|股份).{0,12}(?:出售|转让)|(?:出售|转让).{0,20}(?:资产|股权|股份)", title):
        return ASSET_SALE if not re.search(r"股东|控制人|权益变动|协议转让股份|收购", title) else CONTROL_TAKE
    if re.search(r"收购|受让.{0,12}股权|(?:购买|受让).{0,15}(?:股权|资产)|资产重组|并购", title):
        return CONTROL_TAKE
    if CONTROL.search(title) or re.search(r"复牌.{0,20}(?:并购|重组)", title):
        return "控制权或重组复牌"
    if re.search(r"(?:重大|采购|销售|经营|项目|签订|签署|正式).{0,8}(?:合同|订单)|中标|重新签订合同|(?:框架|意向).{0,8}协议", title):
        return ORDER
    if "回购" in title and ("注销" in title or "进展" in title):
        return "大额回购注销"
    if re.search(r"实际控制人|实控人", title) and "增持" in title:
        return "实控人增持"
    return None


def control_stage(title, text):
    if CLOSE_CONTROL.search(text) or ("复牌" in title and re.search(r"完成.{0,15}(?:过户|交割)", text)):
        return "完成过户复牌"
    if re.search(r"(?:签署|签订).{0,12}(?:框架|意向)|处于(?:初步)?筹划阶段", title + text[:1000]) and not re.search(
            r"(?:已签署|已签订).{0,16}(?:正式|有约束力的)(?:协议|合同)", text[:2100]):
        return "筹划停牌"
    if re.search(r"(?:已签署|已签订|签署了|签订了).{0,28}(?:股权|股份|托管|收购|转让)协议|签署.{0,20}(?:股权|股份|托管|收购|转让)协议|已将.{0,40}托管|进行托管|托管安排", text):
        return "审批待交割" if re.search(r"尚(?:需|待)|待.{0,8}(?:审批|交割|过户)|报.{0,8}批准", text) else "签署股权转让或托管协议"
    if re.search(r"尚(?:需|待)|拟.{0,18}(?:收购|取得|划转)|待.{0,8}(?:审批|交割|过户)", text):
        return "审批待交割"
    return "筹划停牌"


def to_yuan(number, unit):
    if unit in AMOUNT_SCALE:
        return number * AMOUNT_SCALE[unit]
    prefix = unit[0] if unit[0] in "万亿" else ""
    scale = {"万": 10_000, "亿": 100_000_000}.get(prefix, 1)
    return number * scale * FX[unit[len(prefix):]]


def proof_values(text, label, *, bound=None, window=22):
    for match in re.finditer(label, text):
        section = re.split(r"[。；;]", text[match.end():match.end()+window+45], maxsplit=1)[0]
        section = re.sub(r"([0-9])\s+(?=[,，.][0-9]|[元万亿])", r"\1", section)
        table_unit = re.match(r"[（(](?:单位[:：]?)?([^）):：]{1,7})[）)]|单位[:：]?([^）):：]{1,7})[）):：]", section)
        if table_unit and (table_scale := table_unit[1] or table_unit[2]) in set(AMOUNT_SCALE) | set(FX) | {"万美元", "亿美元", "万港元", "亿港元", "万欧元", "亿欧元"}:
            section = re.sub(rf"^({NUMBER})(?![\d,.])", rf"\1{table_scale}", section[table_unit.end():].lstrip("|:："))
        ranged = MONEY_RANGE.search(section)
        single = AMOUNT.search(section)
        if ranged and ranged.start() <= window and (not single or ranged.start() <= single.start()):
            captures = ((ranged[1], ranged[2] or ranged[4]), (ranged[3], ranged[4]))
            left, right = ranged.start(), ranged.group()
        elif single and single.start() <= window:
            captures, left, right = ((single[1], single[2]),), single.start(), single.group()
        else:
            continue
        qualifier = section[:left]
        if re.search(r"不披露|不予披露|保密|尚未确定|无法确定|未确定|尚未披露|营业收入|净利润|违约金|净资产|保证金", qualifier):
            continue
        if (bound == "upper" and re.search(r"至少|不低于", qualifier) or
                bound == "lower" and re.search(r"至多|最高|不超过|不高于", qualifier)):
            continue
        numbers = [(decimal(number.replace(",", "")), unit) for number, unit in captures]
        if any(number is None or number <= 0 for number, _ in numbers):
            continue
        for number, unit in numbers:
            yield to_yuan(number, unit), unit, right
        return


def assess(kind, title, text):
    body = re.sub(r"[\s\u3000]+", "", unicodedata.normalize("NFKC", text))
    if not body:
        return None, "公告原文暂未提取到可读文本"
    if kind in (CONTROL_TAKE, "控制权或重组复牌"):
        stage = control_stage(title, body)
        if stage == "完成过户复牌":
            return {"kind": kind, "stage": stage, "note": "原文确认过户、交割或控制权已变更"}, None
        if kind == "控制权或重组复牌":
            return None, f"{stage}，控制权尚未交割或过户"
        clause = re.search(r"(?:购买|收购|受让)(?:(?![。；]).){0,75}?(?:(\d+(?:\.\d+)?)%的?(?:股权|股份)|取得.{0,18}(?:控制权|控股权))", body)
        if not clause:
            # Disclosures often state the agreed majority percentage and consequent control in separate clauses.
            intent = re.search(r"拟(?:以现金方式)?(?:购买|收购|受让)|本次(?:交易|收购)", body[:3500])
            control = re.search(r"(?:将|并)(?:直接)?(?:取得|获得).{0,18}(?:控制权|控股权)", body[:3500])
            if not (intent and control):
                return None, "未明确披露收购至少 50% 股权或取得控制权"
        elif clause[1] and D(clause[1]) < 50 and not re.search(r"(?:将|并)(?:直接)?(?:取得|获得).{0,18}(?:控制权|控股权)", body[clause.end():clause.end()+100]):
            return None, "披露的收购比例低于 50%，未证实取得控制权"
        if re.search(r"(?:不|未能)取得.{0,12}(?:控制权|控股权)|终止本次(?:交易|收购)", body[:1800]):
            return None, "原文明确未取得控制权或已终止交易"
        if stage == "筹划停牌" and not re.search(r"停牌", title + body[:1200]):
            stage = "筹划"
        return {"kind": CONTROL_TAKE, "stage": stage,
                "pending": stage != "完成过户复牌", "note": f"公司正式披露拟取得控制权 · {stage}"}, None
    if kind == ASSET_SALE:
        label = (r"(?:预计|将|有望)(?:将|可|合计|为公司|使公司|对公司|给公司|为上市公司|对上市公司)*"
                 r"(?:增加|增厚|实现|产生)(?:公司|上市公司|当期|本期|归属于上市公司股东的|本年度|(?:20\d{2})?年度)*"
                 r"(?:归母净利润|税前利润|利润总额|净利润|投资收益|处置收益)"
                 r"|(?:新增|增加|增厚)(?:归母净利润|税前利润|利润总额)")
        values = list(proof_values(body, label, window=40))
        if not values:
            return None, "未提取到本次转让预计增厚的净利润或税前利润"
        amount, _, raw = min(values)
        # Earnings and accounting gains are different. Accept the latter only if text identifies its profit impact.
        if not re.search(r"归母净利润|归属于上市公司股东的净利润|税前利润|利润总额|净利润", body):
            return None, "仅披露投资或处置收益，未明确利润影响"
        if amount < 50_000_000:
            return None, f"预计增厚利润 {amount/10_000:,.0f} 万元，低于 5,000 万元"
        return {"kind": kind, "yuan": int(amount), "note": f"原文披露预计增厚利润 {raw}"}, None
    if kind == "业绩超预期":
        before = list(proof_values(body, r"(?:前次|原)(?:预计|预告).{0,16}(?:归母净利(?:润)?|归属于.{0,12}净利润)|(?:上次|前次)归母净利润预告值", bound="upper"))
        after = list(proof_values(body, r"(?:本次|修正后|实际)(?:预计|实现)?.{0,16}(?:归母净利(?:润)?|归属于.{0,12}净利润)", bound="lower"))
        if (before and after and not re.search(r"(?:净利润|预计|原预计|前次预计).{0,8}(?:亏损|为负)", body[:1100])
                and all(unit in AMOUNT_SCALE for _, unit, _ in before + after)):
            ceiling = max(n for n, _, _ in before)
            floor = min(n for n, _, _ in after)
            if floor >= ceiling * D("1.2"):
                return {"kind": kind, "note": f"本次归母净利下限较前次预告上限高 {(floor/ceiling-1)*100:.1f}%"}, None
        if first := first_disclosure(title, text):
            return {"kind": kind, **first}, None
        return None, ("向上修正幅度低于 20% 或缺少可比的正利润区间" if re.search("修正|更正|前次|原预告", title+body[:300])
                      else "业绩增幅低于 50% 或归母/扣非正利润及金额下限未核实")
    match = {
        ORDER: AMOUNT_LABEL,
        "大额回购注销": r"回购(?:实际)?(?:总金额|总额|资金总额|金额)|支付(?:的)?总金额",
        "实控人增持": r"增持(?:股份)?(?:总金额|总额|金额)|增持资金总额",
    }.get(kind)
    if not match:
        return None, "公告类型不在硬催化核验范围"
    if kind == "大额回购注销" and "注销" not in title:
        return None, "月度回购进展非注销"
    if kind == ORDER and re.search(r"框架|意向书|意向协议|尚未签订", title) and not re.search(
            r"具有法律约束力|最低采购义务|不可撤销(?:订单|合同)", body):
        return None, "框架意向协议无约束金额"
    if kind == ORDER and re.search(r"中标候选人|预中标|预成交", title):
        return None, "仅为预中标或候选人，正式中标尚未确认"
    values = list(proof_values(body, match, window=60 if kind == ORDER else 22))
    if not values and kind == ORDER:
        values = list(proof_values(body, r"采购订单|订单约定|订单总价|合同总价|合同标的及金额", window=60))
    if not values:
        if kind == ORDER and re.search(r"价格公式|分档定价|浮动定价|指数挂钩", body):
            return None, "公告仅披露价格公式或浮动定价，未披露固定合同金额"
        return None, "未提取到明确合同金额" if kind == ORDER else "未提取到已实施的明确金额"
    amount, unit, published = min(values)
    if kind == ORDER:
        implied = amount
        reported = list(proof_values(body, r"(?:折合|折算)(?:人民币)?(?:约为|约|为)?", window=10))
        if unit not in AMOUNT_SCALE and reported and D(".90") <= reported[0][0] / implied <= D("1.10"):
            amount = reported[0][0]
            fx_note = f"（公告折合人民币 {amount/10_000:,.0f} 万元）"
        else:
            fx_note = "" if unit in AMOUNT_SCALE else f"（保守折合人民币 {amount/10_000:,.0f} 万元）"
        ratio = re.search(r"(?:占|相当于)(?:本|该|上市)?公司.{0,48}?(?:经审计)?营业收入(?:的|比例为|约为|为)?(" + NUMBER + r")%", body)
        revenue_ratio = float(quantity(ratio[1])) if ratio else None
        replacement = "重新签订" in title and bool(re.search(r"替代原合同|对原合同.*调整|对原合同进行补充", body[:3000]))
        term = re.search(r"(?:履约|运营|合作|服务|特许经营)(?:期|期限).{0,14}(?<!\d)(?:[3-9]|[1-9]\d|三|四|五|六|七|八|九|十)年(?!\d|度)", body)
        long_term = replacement or bool(term or ENGINEERING.search(title + body[:5000]) and
                                        re.search("日常经营|重新签订|施工|特许经营|运营服务", title+body[:1200]))
        return {"kind": kind, "note": f"原文明确披露 {published}{fx_note}", "yuan": int(amount),
                "revenueRatio": revenue_ratio, "longCycle": long_term, "replacement": replacement,
                "lowerBound": bool(re.search(re.escape(published) + r"(?:\([^)]{0,10}\))?(?:以上|及以上|起)", body)),
                "amountFloor": 100_000_000 if "重大" not in title else 50_000_000}, None
    minimum = 100_000_000 if kind == "大额回购注销" else 30_000_000
    if unit not in AMOUNT_SCALE or amount < minimum:
        return None, f"实际披露金额 {amount/10000:,.0f} 万元，低于 {minimum/10000:,.0f} 万元"
    if not re.search(r"已(?:回购|增持|实施)|累计(?:回购|增持)|实施(?:完成|完毕)", body):
        return None, "仅披露拟实施，未证实已回购或增持"
    return {"kind": kind, "note": f"原文明确披露 {published}", "yuan": int(amount)}, None


def verify(kind, title, text, *, explain=False):
    proof, reason = assess(kind, title, text)
    if explain:
        return proof, reason
    if proof and kind == ORDER and proof["yuan"] < proof["amountFloor"] and (proof["revenueRatio"] or 0) < 20:
        return None
    return proof


def risk_kind(text):
    if TERMINATED.search(text):
        return "终止事项"
    for kind, pattern in (("监管问询", REGULATORY), ("立案、诉讼或退市风险", RISK)):
        for hit in pattern.finditer(text):
            if not NO_RISK.search(text[max(0, hit.start()-24):hit.start()]):
                if kind != "监管问询" and re.search(r"赔偿|诉讼|仲裁|判决", text) and re.search(r"\d+(?:\.\d+)?亿元", text):
                    return "大额赔偿或诉讼"
                return kind
    return None


def negative_notice(title, day):
    return (bool(risk_kind(title))
            or bool(risk_evidence([{"title": title, "date": day.isoformat()}], day, mode="公告"))
            or (not re.search(r"不存在|未涉及|未取消|不涉及", title) and
                bool(re.search(r"取消(?:中标|采购结果)|中标(?:结果)?被取消|(?:终止|解除)(?:重大)?(?:合同|订单)|(?:合同|订单)(?:终止|解除)|澄清.{0,14}(?:不实|传闻)", title))))


def notice_priority(item):
    title = item["title"]
    kind = announcement_kind(title) if item["source"] == "cninfo" else None
    priority = {CONTROL_TAKE:6, ASSET_SALE:6, "控制权或重组复牌":5, "业绩超预期":4, ORDER:3 if "重大" in title else 2,
                "大额回购注销":1, "实控人增持":1}.get(kind,0)
    return priority, item["published"], item["id"]
