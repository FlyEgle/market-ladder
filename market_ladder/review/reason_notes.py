"""Local-only, dated research annotations; never treat these as official reasons."""
import csv
import datetime as dt
import io
import json
import re
from zoneinfo import ZoneInfo

from market_ladder.core.settings import security_code


FIELDS = {
    "代码": "symbol", "股票代码": "symbol", "code": "symbol", "symbol": "symbol",
    "theme": "theme", "题材": "theme", "板块": "theme", "source": "source_label", "来源": "source_label",
    "sourceLabel": "source_label", "source_label": "source_label", "reason": "reason", "原因": "reason",
    "summary": "summary", "简析": "summary", "摘要": "summary", "stage": "stage", "阶段": "stage",
    "day": "day", "日期": "day",
}


def _input_rows(body):
    value = body.get("rows", body.get("text"))
    if isinstance(value, str):
        text = value.strip().lstrip("\ufeff")
        if text.startswith(("[", "{")):
            value = json.loads(text)
        else:
            parser = csv.DictReader(io.StringIO(text), delimiter="\t")
            if not parser.fieldnames or not any(k.strip() in FIELDS for k in parser.fieldnames):
                raise ValueError("制表文本首行需含代码或题材等字段名")
            value = list(parser)
    if isinstance(value, dict):
        value = value.get("rows", [value])
    if not isinstance(value, list) or not value or not all(isinstance(x, dict) for x in value):
        raise ValueError("请输入非空备注 JSON 行数组，或带表头的制表文本")
    return value


def _fields(row, day, default_source):
    fields = {}
    for key, val in row.items():
        if not isinstance(key, str) or key.strip() not in FIELDS:
            raise ValueError("备注包含未知字段，请检查列名与制表符")
        if val is None:
            continue
        if not isinstance(val, str):
            raise ValueError("备注字段须为文本，证券代码须保留前导零")
        fields[FIELDS[key.strip()]] = val.strip()
    if fields.get("day") and fields["day"] != day:
        raise ValueError("同批备注的交易日须一致")
    symbol = fields.get("symbol", "").lower()
    if symbol:
        match = re.fullmatch(r"(sh|sz)?([0-9]{6})", symbol)
        if not match:
            raise ValueError("请输入有效的沪深股票代码")
        code = security_code(match[2])
        symbol = ("sh" if code.startswith("6") else "sz") + code
        if match[1] and match[0] != symbol:
            raise ValueError("证券代码交易所前缀不匹配")
    theme = fields.get("theme") or None
    if not (symbol or theme) or not any(fields.get(k) for k in ("reason", "summary", "stage")):
        raise ValueError("备注需指定股票或题材，并填写原因、简析或阶段")
    return (symbol or None, theme, fields.get("source_label") or default_source,
            fields.get("reason") or None, fields.get("summary") or None, fields.get("stage") or None)


def import_notes(db, body, config):
    if not config["allow_manual_import"]:
        raise ValueError("本机已关闭手工备注导入")
    day = dt.date.fromisoformat(str(body.get("day", ""))).isoformat()
    action = body.get("action", "save")
    if not db.execute("SELECT 1 FROM session WHERE day=?", (day,)).fetchone():
        raise ValueError("请选择已归档的交易日")
    if action == "clear":
        with db:
            count = db.execute("DELETE FROM manual_theme_notes WHERE day=?", (day,)).rowcount
        return {"day": day, "count": count}
    if action != "save":
        raise ValueError("仅支持按日保存或清空")
    default_source = body.get("sourceLabel", body.get("source_label")) or "本地备注"
    if not isinstance(default_source, str):
        raise ValueError("备注来源须为文本")
    rows = [_fields(row, day, default_source.strip() or "本地备注") for row in _input_rows(body)]
    stamp = dt.datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="microseconds")
    # First statement acquires the SQLite write lock, including on a no-match.
    # Re-importing an unchanged note preserves its timestamp.
    with db:
        for symbol, theme, source, reason, summary, stage in rows:
            db.execute("""UPDATE manual_theme_notes SET reason=?,summary=?,stage=?,updated_at=?
                       WHERE day=? AND symbol IS ? AND theme IS ? AND source_label=?
                       AND (reason IS NOT ? OR summary IS NOT ? OR stage IS NOT ?)""",
                       (reason, summary, stage, stamp, day, symbol, theme, source, reason, summary, stage))
            db.execute("""INSERT INTO manual_theme_notes(day,symbol,theme,source_label,reason,summary,stage,updated_at)
                       SELECT ?,?,?,?,?,?,?,? WHERE NOT EXISTS
                       (SELECT 1 FROM manual_theme_notes WHERE day=? AND symbol IS ? AND theme IS ? AND source_label=?)""",
                       (day, symbol, theme, source, reason, summary, stage, stamp, day, symbol, theme, source))
    return {"day": day, "count": len({row[:3] for row in rows})}


def notes_for(db, days, excluded):
    if not days:
        return []
    placeholders = ",".join("?" for _ in days)
    query = f"""SELECT id,day,symbol,theme,source_label,reason,summary,stage,updated_at FROM manual_theme_notes
                WHERE day IN ({placeholders}) ORDER BY day DESC,updated_at DESC,id DESC"""
    keys = ("id","day","symbol","theme","sourceLabel","reason","summary","stage","updatedAt")
    return [dict(zip(keys, row)) for row in db.execute(query, days) if not row[2] or row[2][2:] not in excluded]
