"""按北京时间日期保存交易计划；手工或同步回填的均线勾选作为计划快照保存。"""
from __future__ import annotations

import json
import math
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Annotated, Literal
from uuid import uuid4

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, ValidationError, computed_field, model_validator

from app.config import settings
from app.market_time import cn_now
from app.services.fs_utils import atomic_write_text

_LOCK = threading.RLock()
_BEIJING = timezone(timedelta(hours=8))
Score = Annotated[int, Field(strict=True, ge=1, le=10)]
Count = Annotated[int, Field(strict=True, ge=0, le=10000)]
Note = Annotated[str, Field(max_length=5000)]
RichText = Annotated[str, Field(max_length=3_000_000)]
Answer = Annotated[bool, Field(strict=True)]


def plan_calendar(year: int) -> dict:
    """Reuse known market dates and the shared calendar; today's probe is independent of regime computation."""
    from app.services import regime_builder, trading_day
    from app.services.data_integrity import _trading_calendar

    now = cn_now()
    today = now.date()
    history = regime_builder.load_regime_history(settings.data_dir)
    known = set(history.get_column("date").to_list()) if not history.is_empty() else set()
    calendar = _trading_calendar()
    if calendar:
        known.update(calendar)
    verdict = trading_day.is_trading_day(now)
    if verdict is True:
        known.add(today)
    elif verdict is False:
        known.discard(today)
    # Do not manufacture weekdays when the calendar capability is unavailable.
    days = sorted(day for day in known if day <= today and day.weekday() < 5)
    previous = next((day for day in reversed(days) if day < today), None)
    return {
        "year": year, "today": today, "today_is_trading": True if today in days else verdict,
        "dates": [day for day in days if day.year == year],
        "previous": previous, "latest": days[-1] if days else None,
    }


class PlanConflictError(ValueError):
    pass


class PlanModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Holding(PlanModel):
    symbol: str = Field(pattern=r"^\d{6}\.(SH|SZ|BJ)$")
    name: str = Field(min_length=1, max_length=100)
    above_ma5: Answer | None = None
    above_ma10: Answer | None = None
    above_ma20: Answer | None = None
    reason: Note = ""
    tomorrow_plan: Note = ""
    plan_followed: Answer | None = None
    stop_loss: Note = ""


class Review(PlanModel):
    answer: Answer | None = None
    reason: Note = ""
    stop_loss: Note = ""
    score: Score | None = None


def _holding_rows(repo, symbols: list[str]) -> dict:
    by_symbol = {}
    if repo is not None:
        frame, _ = repo.get_enriched_latest()
        if not frame.is_empty() and "symbol" in frame.columns:
            selected = frame.filter(pl.col("symbol").is_in(symbols))
            columns = [c for c in ("symbol", "date", "raw_close", "quote_ts", "close", "ma5", "ma10", "ma20") if c in selected.columns]
            selected = selected.select(columns)
            if "date" in selected.columns:
                selected = selected.sort("date", nulls_last=False)
            by_symbol = {row["symbol"]: row for row in selected.to_dicts()}
    return by_symbol


def _valid_price(value) -> bool:
    return value is not None and math.isfinite(value) and value > 0


def holding_quotes(repo, symbols: list[str], freshness) -> list[dict]:
    """批量读取现有股票缓存；原始价缺失时不以复权 close 冒充当前价。"""
    by_symbol = _holding_rows(repo, symbols)
    rows = []
    for symbol in symbols:
        row = by_symbol.get(symbol, {})
        price = row.get("raw_close")
        if not _valid_price(price):
            price = None
        rows.append({"symbol": symbol, "price": price,
                     "quote_freshness": freshness.describe({**row, "close": price})})
    return rows


def plan_day_prices(repo, day: date, symbols: list[str]) -> list[dict]:
    """只读取所选日期的未复权收盘价；缺数或非交易日不回退到其他日期。"""
    by_symbol = {}
    if repo is not None:
        frame = repo.get_daily_batch(symbols, day, day, columns=["symbol", "date", "raw_close"])
        if not frame.is_empty() and {"symbol", "date", "raw_close"} <= set(frame.columns):
            # 仓库最新日快路径可能返回范围外行，必须再次约束到计划日期。
            selected = frame.filter(pl.col("symbol").is_in(symbols) & (pl.col("date") == day))
            by_symbol = {row["symbol"]: row["raw_close"] for row in selected.to_dicts()}
    return [{"symbol": symbol, "price": by_symbol.get(symbol) if _valid_price(by_symbol.get(symbol)) else None,
             "data_date": day.isoformat() if _valid_price(by_symbol.get(symbol)) else None}
            for symbol in symbols]


_SYNC_COLUMNS = ["symbol", "date", "raw_close", "close", "ma5", "ma10", "ma20"]


def _plan_day_holding_rows(repo, day: date, symbols: list[str]) -> dict:
    """读取所选日期的本地 enriched 行；缓存不覆盖时退回本地单股日线计算。"""
    if repo is None:
        return {}

    frame = None
    get_range = getattr(repo, "get_enriched_range", None)
    if callable(get_range):
        frame = get_range(day, day, symbols=symbols, columns=_SYNC_COLUMNS)

    rows = {}
    if frame is not None and set(_SYNC_COLUMNS) <= set(frame.columns) and not frame.is_empty():
        selected = frame.filter(pl.col("symbol").is_in(symbols) & (pl.col("date") == day))
        rows = {row["symbol"]: row for row in selected.to_dicts()}

    # The history cache may cover the date but not a newly listed or backfilled
    # holding. Use the repository's local single-symbol calculation for those rows.
    missing = [symbol for symbol in symbols if symbol not in rows]
    get_daily = getattr(repo, "get_daily", None)
    if callable(get_daily):
        for symbol in missing:
            daily = get_daily(symbol, day, day, columns=_SYNC_COLUMNS)
            if daily.is_empty() or not set(_SYNC_COLUMNS) <= set(daily.columns):
                continue
            selected = daily.filter((pl.col("symbol") == symbol) & (pl.col("date") == day))
            if selected.height:
                rows[symbol] = selected.to_dicts()[-1]
    return rows


def synced_holdings(repo, day: date, symbols: list[str], freshness) -> list[dict]:
    by_symbol = _plan_day_holding_rows(repo, day, symbols) if day <= freshness.now.date() else {}
    rows = []
    for symbol in symbols:
        source = by_symbol.get(symbol, {})
        raw_price = source.get("raw_close")
        provenance = freshness.describe({**source, "close": raw_price}, historical=True)
        row = {"symbol": symbol, "price": None, "quote_freshness": provenance,
               "above_ma5": None, "above_ma10": None, "above_ma20": None, "ma5_price": None, "issues": []}
        # 严格使用计划日快照；不允许相邻日期或当前实时行情冒充。
        source_date = str(source.get("date", ""))[:10]
        if (source_date != day.isoformat() or provenance["data_date"] != day.isoformat()
                or not _valid_price(raw_price)):
            row["issues"].append("暂无所选日期的有效行情，保留原有勾选和止损线")
        else:
            row["price"] = raw_price
            # maN 与 enriched.close 都为前复权口径；不得使用 raw_close 比较。
            close = source.get("close")
            for days in (5, 10, 20):
                ma = source.get(f"ma{days}")
                if _valid_price(close) and _valid_price(ma):
                    row[f"above_ma{days}"] = close >= ma
                else:
                    row["issues"].append(f"缺少{days}日均线数据，保留原有勾选")
            ma5 = source.get("ma5")
            if _valid_price(close) and _valid_price(ma5):
                # 同一快照的复权比例换回原价，才能作为实际止损价格。
                price = ma5 * (raw_price / close)
                if _valid_price(price) and price >= 0.005:
                    with localcontext() as context:
                        context.prec = max(28, Decimal(str(price)).adjusted() + 3)
                        row["ma5_price"] = float(Decimal(str(price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            if row["ma5_price"] is None:
                row["issues"].append("无法计算5日均线价格，保留原有止损线")
        rows.append(row)
    return rows


class PlanDraft(PlanModel):
    market_above_ma5: Answer | None = None
    matches_mode: Answer | None = None
    holdings: list[Holding] = Field(default_factory=list, max_length=100)
    highest_board_count: Count | None = None
    limit_up_count: Count | None = None
    limit_down_count: Count | None = None
    market_sentiment: Literal["强势", "震荡", "弱势"] | None = None
    core_theme: str = Field(default="", max_length=500)
    secondary_theme: str = Field(default="", max_length=500)
    holding_execution: Note = ""
    target_stocks: Note = ""
    holding_execution_followed: Answer | None = None
    target_stocks_followed: Answer | None = None
    execution_review: Review = Field(default_factory=Review)
    ma5_review: Review = Field(default_factory=Review)
    ma20_review: Review = Field(default_factory=Review)
    self_assessment: RichText = ""

    @model_validator(mode="after")
    def unique_holdings(self):
        symbols = [holding.symbol for holding in self.holdings]
        if len(symbols) != len(set(symbols)):
            raise ValueError("持仓标的不能重复添加")
        return self


class SavePlan(PlanDraft):
    revision: str | None = Field(default=None, max_length=36)


class TradingPlan(SavePlan):
    schema_version: Literal[1] = 1
    date: date
    updated_at: str | None = None

    @computed_field
    @property
    def overall_score(self) -> float | None:
        scores = [self.execution_review.score, self.ma5_review.score, self.ma20_review.score]
        if any(score is None for score in scores):
            return None
        return round(sum(scores) / 3, 1)


def _folder():
    return settings.data_dir / "user_data" / "trading_plans"


def _path(day: date):
    folder = _folder().resolve()
    path = folder / f"{day.isoformat()}.json"
    if path.resolve().parent != folder:
        raise PlanConflictError("交易计划文件位置异常，已停止读写")
    return path


def _read(day: date) -> TradingPlan:
    path = _path(day)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return TradingPlan(date=day)
    try:
        plan = TradingPlan.model_validate_json(raw)
    except ValidationError as exc:
        raise PlanConflictError("交易计划格式异常或版本不兼容，请先检查备份，原文件未被覆盖") from exc
    if plan.date != day or not plan.revision or not plan.updated_at:
        raise PlanConflictError("交易计划日期或保存信息异常，原文件未被覆盖")
    return plan


def get_plan(day: date) -> TradingPlan:
    with _LOCK:
        return _read(day)


def list_dates() -> list[str]:
    folder = _folder()
    if not folder.exists():
        return []
    dates = []
    for path in folder.glob("*.json"):
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if path.is_file() and day.isoformat() == path.stem:
            dates.append(path.stem)
    return sorted(dates, reverse=True)


def list_scores(year: int) -> list[dict]:
    """一次读取指定年份的已保存评分，不生成空计划或读取其他年份正文。"""
    with _LOCK:
        rows = []
        for path in sorted(_folder().glob(f"{year:04d}-??-??.json")):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if day.year != year or day.isoformat() != path.stem or not path.is_file():
                continue
            plan = _read(day)
            rows.append({"date": day.isoformat(), "overall_score": plan.overall_score})
        return rows


def save_plan(day: date, draft: SavePlan) -> TradingPlan:
    with _LOCK:
        current = _read(day)
        if current.revision != draft.revision:
            raise PlanConflictError("该日期的计划已在其他窗口更新，请保留当前填写内容并重新加载后再保存")
        plan = TradingPlan(
            **draft.model_dump(exclude={"revision"}),
            date=day,
            revision=str(uuid4()),
            updated_at=datetime.now(_BEIJING).isoformat(timespec="seconds"),
        )
        path = _path(day)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(
            plan.model_dump(mode="json", exclude={"overall_score"}), ensure_ascii=False, indent=2,
        ))
        return plan
