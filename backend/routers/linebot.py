"""
LINE Bot integration: webhook subscriber registration + daily alert push.

Environment variables required:
  LINE_CHANNEL_SECRET          – Channel Secret from LINE Developers Console
  LINE_CHANNEL_ACCESS_TOKEN    – Channel Access Token

Subscribers are stored in the `settings` table under key "line_subscribers"
as a JSON array of LINE user IDs.
"""
import base64
import calendar
import hashlib
import hmac
import json
import logging
import math
import os
import re
import uuid
from datetime import date, timedelta

import httpx
from fastapi import APIRouter, Header, HTTPException, Request

from database import get_db, get_setting, set_setting
from grid.adapter import AdapterError, asset_classes_for, commit_fill, evaluate_all
from grid.fees import transaction_tax
from routers.grid import _make_bars_fn, _market_map

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/linebot", tags=["linebot"])

LINE_CHANNEL_SECRET       = os.getenv("LINE_CHANNEL_SECRET", "")
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "")

_PUSH_URL  = "https://api.line.me/v2/bot/message/push"
_REPLY_URL = "https://api.line.me/v2/bot/message/reply"


# ── Helpers ────────────────────────────────────────────────────────────────

def _verify_signature(body: bytes, signature: str) -> bool:
    if not LINE_CHANNEL_SECRET:
        return False
    mac = hmac.new(LINE_CHANNEL_SECRET.encode(), body, hashlib.sha256)
    return hmac.compare_digest(base64.b64encode(mac.digest()).decode(), signature)


def _get_subscribers() -> list[str]:
    raw = get_setting("line_subscribers")
    return json.loads(raw) if raw else []


def _add_subscriber(user_id: str):
    subs = _get_subscribers()
    if user_id not in subs:
        subs.append(user_id)
        set_setting("line_subscribers", json.dumps(subs))
        logger.info("LINE subscriber added: %s", user_id)


def _remove_subscriber(user_id: str):
    subs = _get_subscribers()
    if user_id in subs:
        subs.remove(user_id)
        set_setting("line_subscribers", json.dumps(subs))


# ── Authorization whitelist ──────────────────────────────────────────────────
# Stored in settings under "line_allowed_users" as a JSON array of LINE user IDs.
# Bootstrap: on first read, existing subscribers are grandfathered in; if there
# are none, the first user to interact becomes the owner.

def _get_allowed() -> list[str]:
    raw = get_setting("line_allowed_users")
    if raw is not None:
        return json.loads(raw)
    subs = _get_subscribers()
    if subs:
        set_setting("line_allowed_users", json.dumps(subs))
        logger.info("LINE whitelist initialized from %d existing subscriber(s)", len(subs))
    return subs


def _is_allowed(user_id: str) -> bool:
    allowed = _get_allowed()
    return not allowed or user_id in allowed


def _add_allowed(user_id: str):
    allowed = _get_allowed()
    if user_id not in allowed:
        allowed.append(user_id)
        set_setting("line_allowed_users", json.dumps(allowed))
        logger.info("LINE user authorized: %s", user_id)


def _remove_allowed(user_id: str):
    allowed = _get_allowed()
    if user_id in allowed:
        allowed.remove(user_id)
        set_setting("line_allowed_users", json.dumps(allowed))
        logger.info("LINE user deauthorized: %s", user_id)


def _auth_headers() -> dict:
    return {"Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}"}


def _push_sync(user_id: str, text: str):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        return
    try:
        with httpx.Client(timeout=10) as client:
            r = client.post(_PUSH_URL, headers=_auth_headers(),
                            json={"to": user_id, "messages": [{"type": "text", "text": text}]})
            if r.status_code != 200:
                logger.warning("LINE push failed %s: %s", r.status_code, r.text)
    except Exception as e:
        logger.error("LINE push error: %s", e)


async def _reply_async(reply_token: str, text: str):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        return
    async with httpx.AsyncClient(timeout=10) as client:
        await client.post(_REPLY_URL, headers=_auth_headers(),
                          json={"replyToken": reply_token,
                                "messages": [{"type": "text", "text": text}]})


# ── Settlement helpers ──────────────────────────────────────────────────────

def _settlement_date(date_str: str) -> date:
    """Taiwan T+2 settlement: skip weekends."""
    d = date.fromisoformat(date_str)
    added = 0
    while added < 2:
        d += timedelta(days=1)
        if d.weekday() < 5:
            added += 1
    return d


def _is_settled(trade_type: str, trade_date: str) -> bool:
    """Sells never need settlement tracking; a back-dated buy whose T+2 date has
    already passed is settled too (otherwise it would stay pending forever, since
    process_due_settlements() only matches trades settling exactly today)."""
    if trade_type == "sell":
        return True
    return _settlement_date(trade_date) < date.today()


# ── Trade-date parsing ──────────────────────────────────────────────────────
# Accepted user input: YYYY-MM-DD (or YYYY/MM/DD) and MMDD.

_DATE_TOKEN_RE = re.compile(r"^\d{4}(?:[-/]\d{1,2}[-/]\d{1,2})?$")
_DATE_FULL_RE  = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})$")
_DATE_MMDD_RE  = re.compile(r"^(\d{2})(\d{2})$")


def _looks_like_date_token(s: str) -> bool:
    """True for tokens shaped like a date, valid or not — lets the caller report
    a date error instead of silently treating '1350' as a broker name."""
    return bool(_DATE_TOKEN_RE.match(s))


def _parse_trade_date(s: str) -> str | None:
    """Parse a trade date token into an ISO date string, or None if invalid.

    MMDD has its year inferred as the most recent occurrence: trades are always
    already executed, so a date that would land in the future rolls back a year
    (e.g. '1230' typed in January means last December).
    """
    s = s.strip()
    full = _DATE_FULL_RE.match(s)
    if full:
        year, month, day = (int(g) for g in full.groups())
    else:
        mmdd = _DATE_MMDD_RE.match(s)
        if not mmdd:
            return None
        month, day = (int(g) for g in mmdd.groups())
        year = date.today().year
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    if not full and d > date.today():
        try:
            d = date(year - 1, month, day)
        except ValueError:          # 02-29 in a non-leap previous year
            return None
    return d.isoformat()


# ── Alert logic ─────────────────────────────────────────────────────────────

def check_and_push_alerts():
    """Called daily by APScheduler. Checks DB and pushes to LINE subscribers."""
    subscribers = _get_subscribers()
    if not subscribers:
        return

    today = date.today()

    # Guard: skip if alerts were already sent today (prevents duplicate pushes
    # when the endpoint is called manually while APScheduler already ran).
    last_sent = get_setting("line_alerts_last_sent")
    if last_sent == today.isoformat():
        logger.info("LINE alert already sent today (%s), skipping.", today)
        return

    tomorrow = today + timedelta(days=1)
    tomorrow_day = tomorrow.day
    last_day_tomorrow = calendar.monthrange(tomorrow.year, tomorrow.month)[1]
    messages: list[str] = []

    with get_db() as conn:
        accounts = {r["id"]: r for r in conn.execute("SELECT id, name, balance FROM accounts").fetchall()}

        # ── Liability reminders (明日還款) ────────────────────────────
        liabilities = conn.execute(
            "SELECT name, type, amount, monthly_payment, reminder_day, note, account_id "
            "FROM liabilities WHERE reminder_enabled = TRUE AND reminder_day IS NOT NULL"
        ).fetchall()
        for l in liabilities:
            if tomorrow_day == min(l["reminder_day"], last_day_tomorrow):
                msg = (
                    f"🔔 負債還款提醒\n\n"
                    f"項目：{l['name']}（{l['type']}）\n"
                    f"未償餘額：NT${l['amount']:,.0f}"
                )
                if l["monthly_payment"]:
                    msg += f"\n本月應繳：NT${l['monthly_payment']:,.0f}"
                if l["note"]:
                    msg += f"\n備註：{l['note']}"
                msg += "\n\n明日為還款日，請儘早準備款項。"
                messages.append(msg)

        # ── 3. Fund deduction reminders (明日扣款) ───────────────────────
        all_fund_schedules = conn.execute(
            "SELECT f.name, fs.day_of_month, fs.amount, f.account_id "
            "FROM fund_schedules fs JOIN funds f ON fs.fund_id = f.id"
        ).fetchall()
        for fs in all_fund_schedules:
            if min(fs["day_of_month"], last_day_tomorrow) == tomorrow_day:
                acc_name = accounts[fs["account_id"]]["name"] if fs["account_id"] and fs["account_id"] in accounts else None
                msg = f"🏦 基金扣款提醒\n\n基金：{fs['name']}\n扣款金額：NT${fs['amount']:,.0f}"
                if acc_name:
                    msg += f"\n扣款帳戶：{acc_name}"
                msg += "\n\n明日為扣款日，請確認帳戶餘額。"
                messages.append(msg)

        # ── 4. Dividend ex-date reminders (明日除息) ─────────────────────
        dividends = conn.execute(
            "SELECT code, cash_div FROM dividend_records WHERE ex_date = %s AND cash_div > 0",
            (tomorrow.isoformat(),)
        ).fetchall()
        if dividends:
            div_lines = "\n".join(f"  • {d['code']}　每股 NT${d['cash_div']}" for d in dividends)
            messages.append(f"💵 明日股息除息\n\n{div_lines}")

        # ── 4b. Dividend pay-date reminders (今日股息入帳) ────────────────
        pay_today = conn.execute(
            "SELECT code, cash_div FROM dividend_records WHERE pay_date = %s AND cash_div > 0",
            (today.isoformat(),)
        ).fetchall()
        if pay_today:
            shares_map: dict[str, float] = {}
            for t in conn.execute("SELECT code, type, shares FROM trades").fetchall():
                delta = t["shares"] if t["type"] == "buy" else -t["shares"]
                shares_map[t["code"]] = shares_map.get(t["code"], 0) + delta
            pay_lines = []
            for d in pay_today:
                held = shares_map.get(d["code"], 0)
                if held > 0:
                    est = d["cash_div"] * held
                    pay_lines.append(f"  • {d['code']}　每股 NT${d['cash_div']}　約 NT${est:,.0f}")
                else:
                    pay_lines.append(f"  • {d['code']}　每股 NT${d['cash_div']}")
            messages.append(
                f"💵 今日股息入帳\n\n{chr(10).join(pay_lines)}\n\n"
                f"金額以現持股估算，請以券商對帳單為準。"
            )

        # ── 5. Stock settlement reminders (明日 T+2 交割) ────────────────
        all_buy_trades = conn.execute(
            "SELECT code, date, shares, price, fee, account_id FROM trades "
            "WHERE type = 'buy' AND settled = FALSE"
        ).fetchall()

        settle_tomorrow: dict[str, dict] = {}
        for t in all_buy_trades:
            if _settlement_date(t["date"]) != tomorrow:
                continue
            amount = t["shares"] * t["price"] + (t["fee"] or 0)
            key = t["account_id"] or "__none__"
            if key not in settle_tomorrow:
                acc_name = (accounts[t["account_id"]]["name"] if t["account_id"] and t["account_id"] in accounts else "未連結帳戶")
                settle_tomorrow[key] = {"name": acc_name, "amount": 0.0, "codes": []}
            settle_tomorrow[key]["amount"] += amount
            settle_tomorrow[key]["codes"].append(t["code"])

        for info in settle_tomorrow.values():
            codes_str = "、".join(info["codes"][:3])
            if len(info["codes"]) > 3:
                codes_str += f" 等 {len(info['codes'])} 支"
            messages.append(
                f"📅 明日股票交割\n\n"
                f"帳戶：{info['name']}\n"
                f"交割金額：NT${info['amount']:,.0f}\n"
                f"股票：{codes_str}\n\n"
                f"請確認帳戶已有足夠餘額。"
            )

        # ── 6. Balance alert (D-1: warn today if tomorrow's deductions exceed balance) ──
        tomorrow_ded: dict[str, float] = {}

        def _add_ded(account_id: str | None, amt: float) -> None:
            if account_id and account_id in accounts:
                tomorrow_ded[account_id] = tomorrow_ded.get(account_id, 0) + amt

        for l in liabilities:
            if tomorrow_day == min(l["reminder_day"], last_day_tomorrow) and l["monthly_payment"] and l["account_id"]:
                _add_ded(l["account_id"], l["monthly_payment"])

        for fs in all_fund_schedules:
            if min(fs["day_of_month"], last_day_tomorrow) == tomorrow_day:
                _add_ded(fs["account_id"], fs["amount"])

        for t in all_buy_trades:
            if _settlement_date(t["date"]) == tomorrow:
                _add_ded(t["account_id"], t["shares"] * t["price"] + (t["fee"] or 0))

        for account_id, total_due in tomorrow_ded.items():
            acct = accounts.get(account_id)
            if not acct or acct["balance"] >= total_due:
                continue
            shortfall = total_due - acct["balance"]
            messages.append(
                f"⚠️ 明日帳戶餘額不足提醒\n\n"
                f"帳戶：{acct['name']}\n"
                f"帳戶餘額：NT${acct['balance']:,.0f}\n"
                f"明日應扣：NT${total_due:,.0f}\n"
                f"缺口：NT${shortfall:,.0f}\n\n"
                f"請儘速補足款項！"
            )

    set_setting("line_alerts_last_sent", today.isoformat())
    if messages:
        combined = "\n\n─────────────────\n\n".join(messages)
        for uid in subscribers:
            _push_sync(uid, combined)
        logger.info("LINE alert pushed to %d subscriber(s): %d message(s)", len(subscribers), len(messages))
    else:
        logger.debug("LINE alert check: no alerts today")


# ── Command handling ─────────────────────────────────────────────────────────

_HELP_TEXT = (
    "📋 可用指令：\n\n"
    "🔹 股票交易\n"
    "買 代碼 股數 價格 [券商] [日期] [原因 說明文字]\n"
    "例：買 2330 1000 580 元大\n"
    "例：買 2330 1000 580 元大 0815\n"
    "例：買 2330 1000 580 元大 原因 法說會展望佳\n\n"
    "賣 代碼 股數 價格 [券商] [日期] [原因 說明文字]\n"
    "例：賣 2330 1000 600 元大 2026-08-15\n"
    "例：賣 2330 1000 600 原因 停損出場\n\n"
    "日期可省略（預設今天），格式 2026-08-15 或 0815，\n"
    "只寫 MMDD 時自動取最近一次（不會是未來）。\n"
    "原因可省略，寫在最後面，「原因」後的文字全部視為說明。\n\n"
    "🔹 ATR 網格交易\n"
    "網格買 代碼 股數 價格 [日期]\n"
    "例：網格買 2330 500 580\n\n"
    "網格賣 代碼 股數 價格 [日期]\n"
    "例：網格賣 2330 500 600\n\n"
    "只能記錄「已啟用網格」的代碼，手續費依網格現金帳戶連結的券商折數計算\n"
    "（不用另外指定券商）。會依你回報的價格試算網格判斷的份數，\n"
    "跟你打的股數差太多時只會提醒、仍照你的股數記錄；\n"
    "但方向（買/賣）跟網格試算不一致時會拒絕記錄。\n\n"
    "🔹 帳戶金流\n"
    "存入 金額 帳戶名稱\n"
    "例：存入 50000 玉山\n\n"
    "提出 金額 帳戶名稱\n"
    "例：提出 30000 玉山\n\n"
    "轉帳 金額 來源帳戶 目標帳戶\n"
    "例：轉帳 10000 玉山 富邦\n\n"
    "🔹 成交回報匯入\n"
    "直接貼上國泰證券成交回報表格（含「成交時間 委託單號 股號…」表頭），\n"
    "會自動依每筆成交明細記錄買賣交易。\n"
    "補記舊回報時，在表格前面加一行日期即可：\n"
    "0815\n"
    "成交時間 委託單號 股號 …\n"
    "（成交時間欄本身含日期時會自動採用）\n\n"
    "🔹 查詢\n"
    "餘額 – 所有帳戶餘額\n"
    "帳戶 – 帳戶列表\n"
    "券商 – 券商列表\n"
    "幫助 / 指令 / 選單 – 顯示此說明\n\n"
    "🔹 管理\n"
    "授權 LINE-ID – 允許他人使用\n"
    "取消授權 LINE-ID – 移除使用權"
)

_TRADE_CMDS = {"買": "buy", "買入": "buy", "買進": "buy", "賣": "sell", "賣出": "sell", "賣掉": "sell"}
_GRID_TRADE_CMDS = {"網格買": "BUY", "網格買進": "BUY", "網格賣": "SELL", "網格賣出": "SELL", "網格賣掉": "SELL"}
_DEPOSIT_CMDS = {"存入", "存款", "入帳"}
_WITHDRAW_CMDS = {"提出", "提款", "出帳"}
_TRANSFER_CMDS = {"轉帳", "轉出"}


def _parse_number(s: str) -> float | None:
    s = s.replace(",", "").replace("，", "").rstrip("元股張")
    try:
        return float(s)
    except ValueError:
        return None


def _extract_reason(parts: list[str]) -> tuple[list[str], str | None]:
    """Split off a trailing 原因/備註 marker and its free-text tail from the rest of
    token parsing, e.g. '買 2330 1000 580 元大 原因 法說會展望佳' or
    '賣 2330 1000 600 原因:停損出場'. Everything from the marker onward (joined back
    with spaces) becomes the reason; the marker itself is stripped, leaving the
    remaining tokens to be parsed as code/shares/price/broker/date as usual."""
    for i, tok in enumerate(parts):
        if tok in ("原因", "備註", "備注", "note", "Note"):
            reason = " ".join(parts[i + 1:]).strip()
            return parts[:i], (reason or None)
        for prefix in ("原因:", "原因：", "備註:", "備註：", "備注:", "備注："):
            if tok.startswith(prefix):
                reason = " ".join([tok[len(prefix):], *parts[i + 1:]]).strip()
                return parts[:i], (reason or None)
    return parts, None


def _fuzzy_match(rows, name: str, key: str = "name") -> dict | None:
    for r in rows:
        if r[key] == name:
            return dict(r)
    for r in rows:
        if name in r[key] or r[key] in name:
            return dict(r)
    return None


def _resolve_account_id(broker: dict | None) -> str | None:
    """Settlement account for a LINE-recorded trade: the broker's own linked
    account (brokers.account_id) first, falling back to the grid feature's
    default cash account (grid_cash_account_id) when the broker has none set
    or no broker was given at all. Returning None here is what leaves a trade
    permanently un-deducted (process_due_settlements only touches trades with
    an account_id) — callers should warn the user when this happens."""
    if broker and broker.get("account_id"):
        return broker["account_id"]
    return get_setting("grid_cash_account_id")


def _infer_market(code: str) -> str:
    """Code-shape fallback when a code isn't in the trade_markets registry yet:
    US tickers are letters, TW codes are numeric."""
    return "us" if code and code.replace(".", "").isalpha() else "tw"


def _trade_market(code: str) -> str:
    """'tw' or 'us' for a single code, preferring the trade_markets registry
    (the same table trades/grid use). Only for call sites handling one trade
    at a time — a batch should use _bulk_markets_and_asset_classes() instead,
    see its docstring for why."""
    with get_db() as conn:
        row = conn.execute("SELECT market FROM trade_markets WHERE code=%s", (code,)).fetchone()
    return row["market"] if row else _infer_market(code)


def _grid_asset_class(code: str, market: str) -> str:
    """Best-effort asset class for the TW sell tax below, for a single code.
    Only for call sites handling one trade at a time — see
    _bulk_markets_and_asset_classes() for a batch."""
    with get_db() as conn:
        return asset_classes_for(conn, [code], {code: market})[code]


def _bulk_markets_and_asset_classes(codes: list[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Batch version of _trade_market()/_grid_asset_class(): one round-trip for
    every code in `codes` instead of a fresh connection per code. A trade-table
    import processes many rows inside a single already-open `with get_db()`
    block (see _process_trade_table) — opening another connection per row
    there would risk exhausting Postgres/Supabase's connection limit the same
    way routers/grid.py's _market_map() docstring describes for the grid page.
    Returns ({code: market}, {code: asset_class})."""
    if not codes:
        return {}, {}
    with get_db() as conn:
        market_rows = conn.execute(
            "SELECT code, market FROM trade_markets WHERE code = ANY(%s)", (codes,)
        ).fetchall()
        markets = {r["code"]: r["market"] for r in market_rows}
        market_by_code = {c: markets.get(c) or _infer_market(c) for c in codes}
        asset_class_by_code = asset_classes_for(conn, codes, market_by_code)
    return market_by_code, asset_class_by_code


def _calc_fee(shares: float, price: float, broker: dict, market: str = "tw") -> int:
    """Broker commission only — see _calc_tax for the transaction tax, which
    used to be folded into this same number and then double-subtracted by
    fifo.py's own tax calculation (see fifo.py's docstring). Zero for US
    trades: `broker` here is a TW discount broker's fee schedule, and US
    fills go through a separate zero-commission broker (mirrors
    grid/fees.py's brokerage_fee())."""
    if market != "tw":
        return 0
    fns = {"floor": math.floor, "round": round, "ceil": math.ceil}
    round_fn = fns.get(broker["rounding"], math.floor)
    return max(broker["min_fee"], round_fn(shares * price * 0.001425 * broker["discount"]))


def _calc_tax(shares: float, price: float, trade_type: str, asset_class: str, market: str = "tw") -> int:
    """Sell-side TW transaction tax via grid/fees.py's rate table (0% bond
    ETF, 0.1% other ETF, 0.3% individual stock — the same table fifo.py
    uses), replacing the ETF-vs-stock guess this used to hardcode, which
    taxed bond ETFs at 0.1% instead of their actual 0%. Buys and non-TW
    trades are always 0. Callers resolve `asset_class` themselves (via
    _grid_asset_class() for one trade, _bulk_markets_and_asset_classes() for
    a batch) so this stays DB-free and easy to test."""
    if trade_type != "sell" or market != "tw":
        return 0
    return transaction_tax(shares * price, asset_class)


_ACTION_LABEL = {"BUY": "買進", "SELL": "賣出"}


def _record_grid_trade(code: str, action: str, shares: int, price: float, trade_date: str | None) -> str:
    """Implements the 網格買/網格賣 LINE commands.

    There's no LINE-side equivalent of the web UI's "look at /grid/advice,
    then record" flow, so this recomputes the decision at the price you
    report — the same thing /grid/preview does for the web UI's "record a
    late fill" flow (see routers/grid.py's docstring on that endpoint) — and
    takes its rungs/step from that, rather than trusting your shares alone
    to reverse-engineer them. Direction (BUY vs SELL) is a hard requirement:
    if your price implies the opposite side of what you typed, this refuses
    rather than risk pushing the grid's anchor the wrong way. Share count is
    soft: if it's off from what the grid would have suggested, this still
    records your actual shares and just says so in the reply.

    Goes through the exact same grid.adapter.commit_fill() + trades-table
    insert as the web UI's /grid/record, tagged sig_ref='grid' the same way,
    so a LINE-recorded grid fill updates the grid's anchor/rung state
    identically to a web-recorded one and both show up as grid trades in
    reports, not plain buy/sell."""
    markets = _market_map()
    try:
        decisions = evaluate_all(_make_bars_fn(markets), lambda _c: price, codes=[code])
    except AdapterError as exc:
        return f"⚠️ {exc}"
    if not decisions:
        return f"{code} 不是啟用中的網格標的。"
    decision = decisions[0]
    if decision.action == "SKIP":
        return f"⚠️ {code} 無法試算：{'；'.join(decision.blocks) or '未知原因'}"

    implied_side = "SELL" if price > decision.anchor_before else "BUY"
    if implied_side != action:
        return (
            f"⚠️ {code} 現價 {price:.2f} 相對錨點 {decision.anchor_before:.2f}，網格判斷方向是"
            f"「{_ACTION_LABEL[implied_side]}」，跟你打的「{_ACTION_LABEL[action]}」不一致，未記錄。\n"
            f"請確認價格是否正確——方向不一致無法用這個指令記錄，避免網格錨點被推向錯誤方向。"
        )

    warn = None
    if decision.rungs > 0:
        rungs, step = decision.rungs, decision.step
        if abs(decision.shares - shares) > max(decision.lot_shares, 1):
            warn = f"網格試算為 {decision.rungs} 份（{decision.shares:,} 股），跟你打的 {shares:,} 股不同，已用 {shares:,} 股記錄。"
    elif decision.lot_shares > 0:
        rungs = max(1, round(shares / decision.lot_shares))
        step = decision.step
        if decision.blocks:
            # rungs 被風控閘門（現金不足、部位上限、禁止虧損賣出…）壓到 0，
            # 不是單純距錨點太近——把實際擋下的原因顯示出來，不要只說「不到一格」。
            warn = f"網格風控擋下這筆建議（{'；'.join(decision.blocks)}），已依你的股數換算成對應份數記錄。"
        else:
            warn = "現價距錨點不到一格，網格原本不會觸發訊號；已依你的股數換算成對應份數記錄。"
    else:
        return f"⚠️ {code} 無法試算單階股數，未記錄。"

    try:
        result = commit_fill(code, action, shares, price, rungs, step, trade_date=trade_date)
    except AdapterError as exc:
        return f"⚠️ {exc}"

    trade_date = trade_date or date.today().isoformat()
    account_setting = "grid_us_cash_account_id" if result.market == "us" else "grid_cash_account_id"
    account_id = get_setting(account_setting)
    trade_type = "buy" if action == "BUY" else "sell"

    with get_db() as conn:
        broker_row = (
            conn.execute("SELECT id, name FROM brokers WHERE account_id=%s LIMIT 1", (account_id,)).fetchone()
            if account_id else None
        )
        broker_id = broker_row["id"] if broker_row else None
        trade_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO trades(id, code, date, type, shares, price, fee, note, account_id, broker_id, settled)"
            " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (trade_id, code, trade_date, trade_type, shares, price, result.est_fee,
             f"ATR 網格 {result.rungs} 份", account_id, broker_id, _is_settled(trade_type, trade_date)),
        )
        account_name = None
        if account_id:
            acct_row = conn.execute("SELECT name FROM accounts WHERE id=%s", (account_id,)).fetchone()
            account_name = acct_row["name"] if acct_row else None

    amount = shares * price
    reply = (
        f"✅ 網格{_ACTION_LABEL[action]}已記錄\n\n"
        f"股票：{code}\n"
        f"成交日：{trade_date}\n"
        f"股數：{shares:,} 股\n"
        f"價格：NT${price:,.2f}\n"
        f"成交金額：NT${amount:,.0f}\n"
        f"手續費：NT${result.est_fee:,.0f}"
    )
    if result.est_tax:
        reply += f"\n證交稅：NT${result.est_tax:,.0f}"
    reply += (
        f"\n\n📊 網格狀態\n"
        f"份數：{result.rungs} 份\n"
        f"錨點：{result.anchor_before:.3f} → {result.anchor_after:.3f}\n"
        f"階數：{result.rung_before:+d} → {result.rung_after:+d}"
    )
    if trade_type == "buy":
        reply += f"\n交割日：{_settlement_date(trade_date).isoformat()}"
        if account_name:
            reply += f"\n交割帳戶：{account_name}"
        else:
            reply += "\n⚠️ 找不到交割帳戶，這筆買單到期不會自動扣款，請先設定「網格現金帳戶」。"
    elif account_name:
        reply += f"\n交割帳戶：{account_name}"
    if warn:
        reply += f"\n\n⚠️ {warn}"
    return reply


def _process_command(text: str) -> str | None:
    """Parse a LINE text message and execute the command. Returns reply string or None."""
    parts = text.strip().split()
    if not parts:
        return None
    cmd = parts[0]

    # ── Help ────────────────────────────────────────────────────────────────
    if cmd in ("幫助", "help", "Help", "?", "說明", "指令", "指令列表", "選單"):
        return _HELP_TEXT

    # ── Authorization management ─────────────────────────────────────────────
    if cmd == "授權":
        if len(parts) < 2 or not parts[1].startswith("U"):
            return "格式錯誤。範例：授權 Uxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        _add_allowed(parts[1])
        return f"✅ 已授權：\n{parts[1]}\n\n對方重新傳訊即可開始使用。"

    if cmd == "取消授權":
        if len(parts) < 2 or not parts[1].startswith("U"):
            return "格式錯誤。範例：取消授權 Uxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
        allowed = _get_allowed()
        if parts[1] in allowed and len(allowed) <= 1:
            return "無法移除最後一位使用者（白名單清空後任何人都能使用）。"
        _remove_allowed(parts[1])
        _remove_subscriber(parts[1])
        return f"✅ 已取消授權並停止推播：\n{parts[1]}"

    # ── Balance query ────────────────────────────────────────────────────────
    if cmd == "餘額":
        with get_db() as conn:
            rows = conn.execute("SELECT name, balance FROM accounts ORDER BY sort_order").fetchall()
        if not rows:
            return "目前沒有帳戶資料。"
        lines = "\n".join(f"  {r['name']}：NT${r['balance']:,.0f}" for r in rows)
        total = sum(r["balance"] for r in rows)
        return f"💰 帳戶餘額\n\n{lines}\n\n總計：NT${total:,.0f}"

    # ── Account list ─────────────────────────────────────────────────────────
    if cmd == "帳戶":
        with get_db() as conn:
            rows = conn.execute("SELECT name FROM accounts ORDER BY sort_order").fetchall()
        if not rows:
            return "目前沒有帳戶資料。"
        return "🏦 帳戶列表\n\n" + "\n".join(f"  • {r['name']}" for r in rows)

    # ── Broker list ──────────────────────────────────────────────────────────
    if cmd == "券商":
        with get_db() as conn:
            rows = conn.execute("SELECT name, discount, min_fee FROM brokers ORDER BY name").fetchall()
        if not rows:
            return "目前沒有券商資料。"
        lines = "\n".join(
            f"  • {r['name']}　折扣 {r['discount']*100:.0f}%　最低 NT${r['min_fee']}"
            for r in rows
        )
        return f"🏢 券商列表\n\n{lines}"

    # ── Trade commands ───────────────────────────────────────────────────────
    if cmd in _TRADE_CMDS:
        trade_type = _TRADE_CMDS[cmd]
        parts, reason = _extract_reason(parts)
        if len(parts) < 4:
            return f"格式錯誤。範例：{cmd} 2330 1000 580 [券商名稱] [日期] [原因 說明文字]"
        code = parts[1].upper()
        shares = _parse_number(parts[2])
        price = _parse_number(parts[3])
        if shares is None or price is None or shares <= 0 or price <= 0:
            return "股數或價格格式錯誤。"

        # Trailing args are the broker name and/or the trade date, in any order.
        trade_date = None
        broker_token = None
        for token in parts[4:]:
            if _looks_like_date_token(token):
                trade_date = _parse_trade_date(token)
                if trade_date is None:
                    return f"日期「{token}」無效。格式：2026-08-15 或 0815。"
            elif broker_token is None:
                broker_token = token

        broker = None
        broker_name = None
        if broker_token:
            with get_db() as conn:
                brokers = conn.execute("SELECT * FROM brokers").fetchall()
            broker = _fuzzy_match(brokers, broker_token)
            if broker is None:
                return f"找不到券商「{broker_token}」，請先在系統中建立，或傳「券商」查看列表。"
            broker_name = broker["name"]

        market = _trade_market(code)
        fee = _calc_fee(shares, price, broker, market) if broker else 0
        asset_class = _grid_asset_class(code, market) if trade_type == "sell" and market == "tw" else ""
        tax = _calc_tax(shares, price, trade_type, asset_class, market)
        trade_date = trade_date or date.today().isoformat()
        trade_id = str(uuid.uuid4())
        account_id = _resolve_account_id(broker)

        with get_db() as conn:
            conn.execute(
                "INSERT INTO trades(id, code, date, type, shares, price, fee, note, account_id, broker_id, settled)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (trade_id, code, trade_date, trade_type, shares, price, fee, reason or "", account_id,
                 broker["id"] if broker else None, _is_settled(trade_type, trade_date)),
            )
            account_name = None
            if account_id:
                acct_row = conn.execute("SELECT name FROM accounts WHERE id=%s", (account_id,)).fetchone()
                account_name = acct_row["name"] if acct_row else None

        type_str = "買入" if trade_type == "buy" else "賣出"
        amount = shares * price
        reply = (
            f"✅ {type_str}交易已記錄\n\n"
            f"股票：{code}\n"
            f"成交日：{trade_date}\n"
            f"股數：{int(shares):,} 股\n"
            f"價格：NT${price:,.2f}\n"
            f"成交金額：NT${amount:,.0f}\n"
            f"手續費：NT${fee:,.0f}"
        )
        if tax:
            reply += f"\n證交稅：NT${tax:,.0f}"
        if broker_name:
            reply += f"\n券商：{broker_name}"
        if reason:
            reply += f"\n原因：{reason}"
        if trade_type == "buy":
            reply += f"\n交割日：{_settlement_date(trade_date).isoformat()}"
            if account_name:
                reply += f"\n交割帳戶：{account_name}"
            else:
                reply += "\n⚠️ 找不到交割帳戶，這筆買單到期不會自動扣款，請先在券商設定或「網格現金帳戶」設定交割帳戶後手動補上。"
        return reply

    # ── Grid trade commands ─────────────────────────────────────────────────
    if cmd in _GRID_TRADE_CMDS:
        action = _GRID_TRADE_CMDS[cmd]
        if len(parts) < 4:
            return f"格式錯誤。範例：{cmd} 2330 500 580 [日期]"
        code = parts[1].upper()
        shares = _parse_number(parts[2])
        price = _parse_number(parts[3])
        if shares is None or price is None or shares <= 0 or price <= 0:
            return "股數或價格格式錯誤。"

        trade_date = None
        for token in parts[4:]:
            if _looks_like_date_token(token):
                trade_date = _parse_trade_date(token)
                if trade_date is None:
                    return f"日期「{token}」無效。格式：2026-08-15 或 0815。"

        return _record_grid_trade(code, action, int(shares), price, trade_date)

    # ── Deposit ──────────────────────────────────────────────────────────────
    if cmd in _DEPOSIT_CMDS:
        if len(parts) < 3:
            return "格式錯誤。範例：存入 50000 帳戶名稱"
        amount = _parse_number(parts[1])
        if amount is None or amount <= 0:
            return "金額格式錯誤。"
        with get_db() as conn:
            accts = conn.execute("SELECT * FROM accounts").fetchall()
            acct = _fuzzy_match(accts, parts[2])
            if not acct:
                return f"找不到帳戶「{parts[2]}」，請傳「帳戶」查看列表。"
            txn_id = str(uuid.uuid4())
            today = date.today().isoformat()
            conn.execute(
                "INSERT INTO account_transactions(id,date,type,amount,account_id,to_account_id,note)"
                " VALUES(%s,%s,'deposit',%s,%s,NULL,'')",
                (txn_id, today, amount, acct["id"]),
            )
            conn.execute("UPDATE accounts SET balance=balance+%s WHERE id=%s", (amount, acct["id"]))
            new_bal = conn.execute("SELECT balance FROM accounts WHERE id=%s", (acct["id"],)).fetchone()["balance"]
        return (
            f"✅ 存款已記錄\n\n"
            f"帳戶：{acct['name']}\n"
            f"存入：NT${amount:,.0f}\n"
            f"更新後餘額：NT${new_bal:,.0f}"
        )

    # ── Withdrawal ───────────────────────────────────────────────────────────
    if cmd in _WITHDRAW_CMDS:
        if len(parts) < 3:
            return "格式錯誤。範例：提出 30000 帳戶名稱"
        amount = _parse_number(parts[1])
        if amount is None or amount <= 0:
            return "金額格式錯誤。"
        with get_db() as conn:
            accts = conn.execute("SELECT * FROM accounts").fetchall()
            acct = _fuzzy_match(accts, parts[2])
            if not acct:
                return f"找不到帳戶「{parts[2]}」，請傳「帳戶」查看列表。"
            txn_id = str(uuid.uuid4())
            today = date.today().isoformat()
            conn.execute(
                "INSERT INTO account_transactions(id,date,type,amount,account_id,to_account_id,note)"
                " VALUES(%s,%s,'withdrawal',%s,%s,NULL,'')",
                (txn_id, today, amount, acct["id"]),
            )
            conn.execute("UPDATE accounts SET balance=balance-%s WHERE id=%s", (amount, acct["id"]))
            new_bal = conn.execute("SELECT balance FROM accounts WHERE id=%s", (acct["id"],)).fetchone()["balance"]
        return (
            f"✅ 提款已記錄\n\n"
            f"帳戶：{acct['name']}\n"
            f"提出：NT${amount:,.0f}\n"
            f"更新後餘額：NT${new_bal:,.0f}"
        )

    # ── Transfer ─────────────────────────────────────────────────────────────
    if cmd in _TRANSFER_CMDS:
        if len(parts) < 4:
            return "格式錯誤。範例：轉帳 10000 來源帳戶 目標帳戶"
        amount = _parse_number(parts[1])
        if amount is None or amount <= 0:
            return "金額格式錯誤。"
        with get_db() as conn:
            accts = conn.execute("SELECT * FROM accounts").fetchall()
            src = _fuzzy_match(accts, parts[2])
            dst = _fuzzy_match(accts, parts[3])
            if not src:
                return f"找不到來源帳戶「{parts[2]}」。"
            if not dst:
                return f"找不到目標帳戶「{parts[3]}」。"
            if src["id"] == dst["id"]:
                return "來源帳戶與目標帳戶相同。"
            txn_id = str(uuid.uuid4())
            today = date.today().isoformat()
            conn.execute(
                "INSERT INTO account_transactions(id,date,type,amount,account_id,to_account_id,note)"
                " VALUES(%s,%s,'transfer',%s,%s,%s,'')",
                (txn_id, today, amount, src["id"], dst["id"]),
            )
            conn.execute("UPDATE accounts SET balance=balance-%s WHERE id=%s", (amount, src["id"]))
            conn.execute("UPDATE accounts SET balance=balance+%s WHERE id=%s", (amount, dst["id"]))
            src_bal = conn.execute("SELECT balance FROM accounts WHERE id=%s", (src["id"],)).fetchone()["balance"]
            dst_bal = conn.execute("SELECT balance FROM accounts WHERE id=%s", (dst["id"],)).fetchone()["balance"]
        return (
            f"✅ 轉帳已記錄\n\n"
            f"來源：{src['name']}（餘額 NT${src_bal:,.0f}）\n"
            f"目標：{dst['name']}（餘額 NT${dst_bal:,.0f}）\n"
            f"金額：NT${amount:,.0f}"
        )

    return None


# ── Broker trade-confirmation table import ──────────────────────────────────
# Recognizes trade-confirmation tables pasted straight from brokerage emails
# (currently 國泰證券 成交回報), on top of the plain-text 買/賣 commands above.
# Expected columns (tab or 2+ space separated), header row required:
#   成交時間  委託單號  股號  股票名稱  類別  股數  單價  價金  來源別
# The header may be preceded by free-form lines; a date there (e.g. "0815" or
# "日期：2026-08-15") sets the trade date for every row, which is how older
# reports get imported — 成交時間 normally holds a time only.

_TABLE_HEADER_COLS = ["成交時間", "股號", "股票名稱", "類別", "股數", "單價"]

# A 成交時間 cell is usually just "09:03:25", but some exports prefix the date.
_CELL_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")


def _split_table_row(line: str) -> list[str]:
    cols = re.split(r"\t+", line.strip())
    if len(cols) < 6:
        cols = re.split(r" {2,}", line.strip())
    return [c.strip() for c in cols if c.strip() != ""]


def _header_index(lines: list[str]) -> int:
    """Index of the table header among non-empty lines, or -1 if there is none."""
    for i, line in enumerate(lines):
        if all(col in line for col in _TABLE_HEADER_COLS):
            return i
    return -1


def _looks_like_trade_table(text: str) -> bool:
    lines = [l for l in text.splitlines() if l.strip()]
    idx = _header_index(lines)
    return idx >= 0 and len(lines) > idx + 1


def _preamble_date(lines: list[str]) -> str | None:
    """Trade date given on its own line above the table, e.g. '0815' or '日期 0815'."""
    for line in lines:
        for token in line.replace("：", " ").replace(":", " ").split():
            if _looks_like_date_token(token):
                parsed = _parse_trade_date(token)
                if parsed:
                    return parsed
    return None


def _row_date(cell: str) -> str | None:
    """Date embedded in a 成交時間 cell, when the export includes one."""
    m = _CELL_DATE_RE.search(cell)
    if not m:
        return None
    try:
        return date(*(int(g) for g in m.groups())).isoformat()
    except ValueError:
        return None


def _process_trade_table(text: str, broker_hint: str = "國泰") -> str:
    """Parse a pasted brokerage trade-confirmation table and record each fill as
    a trade. Columns: 成交時間 委託單號 股號 股票名稱 類別 股數 單價 [價金 來源別]."""
    lines = [l for l in text.splitlines() if l.strip()]
    header_idx = _header_index(lines)
    rows = lines[header_idx + 1:]

    with get_db() as conn:
        broker = _fuzzy_match(conn.execute("SELECT * FROM brokers").fetchall(), broker_hint)

    # An explicit date above the table wins over whatever the rows carry.
    override_date = _preamble_date(lines[:header_idx])
    today = date.today().isoformat()
    account_id = _resolve_account_id(broker)

    # First pass: parse every row (no DB) so we know every code up front and
    # can fetch market/asset-class for all of them in one round trip below,
    # instead of opening a fresh connection per row inside the insert loop.
    parsed: list[dict] = []
    skipped = 0
    for line in rows:
        cols = _split_table_row(line)
        if len(cols) < 7:
            skipped += 1
            continue
        time_s, order_no, code, name, cls, shares_s, price_s = cols[:7]
        trade_date = override_date or _row_date(time_s) or today
        if "買" in cls:
            trade_type = "buy"
        elif "賣" in cls:
            trade_type = "sell"
        else:
            skipped += 1
            continue

        code = code.strip().upper()
        shares = _parse_number(shares_s)
        price = _parse_number(price_s)
        if not code or (shares is None or price is None or shares <= 0 or price <= 0):
            skipped += 1
            continue

        parsed.append({"order_no": order_no, "code": code, "name": name, "type": trade_type,
                        "shares": shares, "price": price, "date": trade_date})

    markets, asset_classes = _bulk_markets_and_asset_classes(sorted({p["code"] for p in parsed}))

    inserted: list[dict] = []
    with get_db() as conn:
        for p in parsed:
            code, shares, price, trade_type, trade_date = p["code"], p["shares"], p["price"], p["type"], p["date"]
            market = markets[code]
            fee = _calc_fee(shares, price, broker, market) if broker else 0
            tax = _calc_tax(shares, price, trade_type, asset_classes[code], market)
            trade_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO trades(id, code, date, type, shares, price, fee, note, account_id, broker_id, settled)"
                " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (trade_id, code, trade_date, trade_type, shares, price, fee,
                 f"國泰成交回報 {p['order_no']}".strip(), account_id,
                 broker["id"] if broker else None, _is_settled(trade_type, trade_date)),
            )
            inserted.append({"code": code, "name": p["name"], "type": trade_type, "shares": shares,
                              "price": price, "fee": fee, "tax": tax, "date": trade_date})

    if not inserted:
        return "⚠️ 偵測到成交回報表格，但沒有可辨識的成交明細。"

    by_key: dict[tuple, dict] = {}
    for t in inserted:
        key = (t["date"], t["code"], t["type"])
        agg = by_key.setdefault(key, {"name": t["name"], "shares": 0.0, "amount": 0.0, "fee": 0.0, "tax": 0.0})
        agg["shares"] += t["shares"]
        agg["amount"] += t["shares"] * t["price"]
        agg["fee"] += t["fee"]
        agg["tax"] += t["tax"]

    sections: list[str] = []
    for trade_date in sorted({k[0] for k in by_key}):
        detail_lines = []
        for (d, code, trade_type), agg in by_key.items():
            if d != trade_date:
                continue
            type_str = "買入" if trade_type == "buy" else "賣出"
            avg_price = agg["amount"] / agg["shares"] if agg["shares"] else 0
            tax_part = f"　證交稅：NT${agg['tax']:,.0f}" if agg["tax"] else ""
            detail_lines.append(
                f"  • {code} {agg['name']}　{type_str}\n"
                f"    股數：{int(agg['shares']):,}　均價：{avg_price:,.2f}\n"
                f"    金額：NT${agg['amount']:,.0f}　手續費：NT${agg['fee']:,.0f}{tax_part}"
            )
        header = f"📅 成交日：{trade_date}"
        if any(k[2] == "buy" for k in by_key if k[0] == trade_date):
            header += f"（交割日 {_settlement_date(trade_date).isoformat()}）"
        sections.append(header + "\n" + "\n".join(detail_lines))

    reply = f"✅ 已匯入國泰成交回報 {len(inserted)} 筆\n\n" + "\n\n".join(sections)
    if broker is None:
        reply += "\n\n⚠️ 找不到「國泰」券商設定，手續費以 0 計算，請先在系統中建立券商後補記。"
    elif account_id is None:
        reply += "\n\n⚠️ 找不到交割帳戶，買單到期不會自動扣款，請先在券商設定或「網格現金帳戶」設定交割帳戶後手動補上。"
    if skipped:
        reply += f"\n\n（{skipped} 行無法辨識已略過）"
    return reply


# ── Webhook endpoint ─────────────────────────────────────────────────────────

@router.post("/webhook")
async def webhook(request: Request, x_line_signature: str = Header(...)):
    body = await request.body()

    if LINE_CHANNEL_SECRET and not _verify_signature(body, x_line_signature):
        raise HTTPException(status_code=400, detail="Invalid signature")

    payload = json.loads(body)
    for event in payload.get("events", []):
        user_id     = event.get("source", {}).get("userId")
        event_type  = event.get("type")
        reply_token = event.get("replyToken")

        if not user_id:
            continue

        # Whitelist gate: unauthorized users are never subscribed and cannot
        # run commands; they only get a rejection with their own ID so the
        # owner can authorize them.
        if not _is_allowed(user_id):
            if event_type == "message" and reply_token:
                await _reply_async(
                    reply_token,
                    "此 Bot 為私人財務助理，未開放使用。\n\n"
                    f"您的 LINE ID：\n{user_id}\n\n"
                    f"如需使用，請由管理者傳送：\n授權 {user_id}",
                )
            logger.warning("LINE unauthorized access attempt: %s", user_id)
            continue

        is_new = user_id not in _get_subscribers()
        if event_type in ("follow", "message"):
            _add_allowed(user_id)   # persist bootstrap owner on first contact
            _add_subscriber(user_id)

        if event_type == "message" and reply_token:
            msg_text = event.get("message", {}).get("text", "")
            if is_new:
                await _reply_async(
                    reply_token,
                    "已訂閱提醒通知 ✓\n\n"
                    "我會在以下情況主動通知您：\n"
                    "• 🔔 負債還款提醒日\n"
                    "• 🏦 基金扣款日\n"
                    "• 💵 股息除息日\n"
                    "• 📅 股票交割日（T+2）\n"
                    "• ⚠️ 明日帳戶餘額不足預警\n"
                    "• 🚨 停損／🎯 停利／📉 加碼到價（平日 13:00）\n"
                    "• 📉 持股單日重挫（平日 14:30）\n"
                    "• 📊 籌碼異動（平日 19:00）\n"
                    "• 🔍 全市場外資+投信連3買掃描（平日 19:30）\n"
                    "• 🎉 淨資產新高與回撤警示\n"
                    "• 📊 週報（週日 20:00）、月結（每月 1 日）\n\n"
                    "每日彙整通知時間：17:00\n\n"
                    "傳「幫助」查看可用指令。",
                )
            elif msg_text and _looks_like_trade_table(msg_text):
                try:
                    r = _process_trade_table(msg_text)
                except Exception as e:
                    logger.error("LINE trade table import error: %s", e)
                    r = "成交回報表格處理失敗，請確認格式後再試。"
                await _reply_async(reply_token, r)
            elif msg_text:
                lines = [l.strip() for l in msg_text.splitlines() if l.strip()]
                replies: list[str] = []
                for line in lines:
                    try:
                        r = _process_command(line)
                    except Exception as e:
                        logger.error("LINE command error (%s): %s", line, e)
                        r = f"「{line}」處理失敗，請確認格式後再試。"
                    if r is None:
                        r = f"「{line}」無法識別指令。\n傳「幫助」查看可用指令。"
                    replies.append(r)
                await _reply_async(reply_token, "\n\n─────────────────\n\n".join(replies))

    return {"status": "ok"}


# ── Stop-loss check ──────────────────────────────────────────────────────────

def check_stop_loss_alerts():
    """Called at 13:00 on weekdays. Pushes stop-loss triggered alerts."""
    if date.today().weekday() >= 5:
        return

    subscribers = _get_subscribers()
    if not subscribers:
        return

    with get_db() as conn:
        rows = conn.execute(
            "SELECT ts.code, ts.stop_loss, COALESCE(tm.market, 'tw') AS market "
            "FROM tracked_stocks ts "
            "LEFT JOIN trade_markets tm ON ts.code = tm.code "
            "WHERE ts.stop_loss IS NOT NULL AND ts.stop_loss != '' "
            "AND ts.status = 'holding'"
        ).fetchall()

    targets = []
    for r in rows:
        try:
            sl = float(r["stop_loss"])
            if sl > 0:
                targets.append({"code": r["code"], "market": r["market"], "stop_loss": sl})
        except (ValueError, TypeError):
            continue

    if not targets:
        return

    import concurrent.futures
    import math
    import yfinance as yf

    def _safe(p) -> float | None:
        try:
            f = float(p)
            return f if f > 0 and not math.isnan(f) else None
        except Exception:
            return None

    def _fetch(item: dict) -> tuple[str, float | None, float]:
        code, market, sl = item["code"], item["market"], item["stop_loss"]
        if market == "us":
            try:
                return code, _safe(yf.Ticker(code).fast_info.last_price), sl
            except Exception:
                return code, None, sl
        for suffix in (".TW", ".TWO"):
            try:
                p = _safe(yf.Ticker(code + suffix).fast_info.last_price)
                if p is not None:
                    return code, p, sl
            except Exception:
                continue
        return code, None, sl

    triggered: list[tuple[str, float, float]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futures = {pool.submit(_fetch, item): item for item in targets}
        for fut in concurrent.futures.as_completed(futures, timeout=30):
            try:
                code, price, sl = fut.result()
                if price is not None and price <= sl:
                    triggered.append((code, price, sl))
            except Exception as e:
                logger.warning("Stop-loss price fetch error: %s", e)

    if not triggered:
        logger.debug("Stop-loss check: no triggers at 13:00")
        return

    lines = "\n".join(
        f"  • {code}　現價 {price:.2f}（停損 {sl:.2f}）"
        for code, price, sl in triggered
    )
    msg = (
        f"🚨 停損提醒\n\n"
        f"以下股票已觸及停損價格：\n{lines}\n\n"
        f"請確認是否執行停損。"
    )
    for uid in subscribers:
        _push_sync(uid, msg)
    logger.info("LINE stop-loss alert pushed: %d stock(s) triggered", len(triggered))


# ── Manual trigger (for testing) ─────────────────────────────────────────────

@router.post("/push-test")
async def push_test():
    """Manually trigger alert check (for testing)."""
    import asyncio
    await asyncio.to_thread(check_and_push_alerts)
    return {"status": "ok", "subscribers": len(_get_subscribers())}


@router.post("/push-test-features/{name}")
async def push_test_features(name: str):
    """Manually trigger one of the scheduled push jobs (for testing).
    name: price | drop | networth | nosl | chips | marketscan | weekly | monthly"""
    import asyncio
    import push_alerts as pa
    jobs = {
        "price":      pa.check_price_alerts,
        "drop":       pa.check_daily_drop_alerts,
        "networth":   pa.check_net_worth_alerts,
        "nosl":       pa.check_no_stop_loss_reminder,
        "chips":      pa.check_chip_alerts,
        "marketscan": pa.scan_market_chips,
        "weekly":     pa.send_weekly_report,
        "monthly":    pa.send_monthly_report,
    }
    if name not in jobs:
        raise HTTPException(404, f"unknown job, choose from: {', '.join(jobs)}")
    await asyncio.to_thread(jobs[name])
    return {"status": "ok", "job": name}


@router.post("/push-test-sl")
async def push_test_sl():
    """Manually trigger stop-loss check (for testing)."""
    import asyncio
    await asyncio.to_thread(check_stop_loss_alerts)
    return {"status": "ok", "subscribers": len(_get_subscribers())}
