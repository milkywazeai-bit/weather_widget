"""메리츠증권 Open API 클라이언트 (해외주식 예약주문 · 체결 · 일봉).

인증·요청·연속조회 부분은 meritz-bot(milkywazeai-bit/meritz-bot)의 검증된 코드를 따랐다.
명세: github.com/meritz-securities/open-api (openapi.json, corrections.json, docs/faq.md)
  - 앱키 1개 = 계좌 1개. 계좌번호는 요청에 넣지 않는다.
  - 오류는 HTTP 500 + rsp_cd. 주문 성공 = rsp_cd 5620 + warn_cls_code 0.
  - 예약 시작/종료일은 미국 현지 거래일. 접수는 평일 09:00~22:30 KST(서머타임 21:30).
  - 기간잔량 예약을 취소해도 그날 이미 발주된 주문은 따로 취소해야 한다.
  - 시세(일봉) API 는 rsp_cd 가 깨져 올 수 있어 data 유무로 성공을 판정하고, 다음 페이지는 본문 tr_cont=1.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import requests

log = logging.getLogger("meritz")

DEFAULT_BASE_URL = "https://openapi.imeritz.com:9443"
TOKEN_PATH = "/oauth2/token"
RESERVE_PATH = {"BUY": "/trading/v1/overseas/reserved-orders/buy",
                "SELL": "/trading/v1/overseas/reserved-orders/sell"}
RESERVED_PATH = "/trading/v1/overseas/reserved-orders"
RESERVE_CANCEL_PATH = "/trading/v1/overseas/reserved-orders/cancel"
TODAY_PATH = "/trading/v1/overseas/orders/today"
ORDER_CANCEL_PATH = "/trading/v1/overseas/orders/cancel"
HISTORY_PATH = "/trading/v1/overseas/orders/history"
ESTIMATE_PATH = "/trading/v1/overseas/orders/estimate"
HOLDINGS_PATH = "/accounts/v1/me/overseas/holdings"
CANDLES_PATH = "/market/v1/overseas/candles/days"

EXCHANGE_VENDOR = {"NASDAQ": "0537", "NYSE": "0321", "AMEX": "0066"}
MARKET_CODE = {"NASDAQ": "OQ", "NYSE": "NY", "AMEX": "AX"}

# 예약 호가유형 (rsev_aspr_tpcd)
ASPR_LIMIT, ASPR_LOC, ASPR_MOC = "1", "5", "7"
# 예약 방식 (oder_rsev_cls_code)
RSEV_NORMAL, RSEV_PERIOD_REMAIN = "1", "2"
# 발주 시각 (oder_rsev_hour_clcd)
HOUR_OPEN = "0"

ORDER_OK = "5620"
QUERY_OK = {"5762", "5766", "5820"}
TOKEN_DEAD = {"EGW00121", "EGW00123"}
RATE_LIMITED = "EGW00200"


def mac_address() -> str:
    n = uuid.getnode()
    return "".join(f"{(n >> s) & 0xFF:02X}" for s in range(40, -1, -8))


def ymd(d: date) -> str:
    return d.strftime("%Y%m%d")


def D(v) -> Decimal:
    try:
        return Decimal(str(v).replace("\x00", "").strip() or "0")
    except Exception:
        return Decimal(0)


def _msg(body) -> str:
    if not isinstance(body, dict):
        return str(body)[:200]
    parts = [str(body.get(k) or "").strip() for k in ("rsp_cd", "rsp_msg", "rsp_sub_msg")]
    return " ".join(p for p in parts if p)


def _rows(body) -> list[dict]:
    data = body.get("data") if isinstance(body, dict) else None
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    return [data] if isinstance(data, dict) else []


def symbol_of(iscd: str) -> str:
    return str(iscd or "").strip().split(".")[0].upper()


@dataclass
class Reserve:
    side: str                 # BUY | SELL
    aspr: str                 # ASPR_*
    qty: int
    price: Decimal            # 0 for MOC
    rsev_cls: str             # RSEV_*
    start: date               # US trading day
    end: date
    hour: str = HOUR_OPEN


@dataclass
class ReserveResult:
    ok: bool
    no: str | None = None
    date: str | None = None
    message: str = ""
    unknown: bool = False     # 응답 없음: 접수됐을 수도 있음 → 재주문 전에 조회


@dataclass
class Reservation:
    date: str
    no: str
    side: str
    aspr: str
    rsev_cls: str
    price: Decimal
    qty: Decimal
    filled: Decimal
    start: str
    end: str
    cancellable: bool


@dataclass
class Execution:
    key: str                  # 체결 고유키 (주문일자-주문번호-체결번호)
    side: str
    order_price: Decimal
    aspr: str
    qty: Decimal
    price: Decimal
    amount: Decimal
    filled_at: str            # "YYYY-MM-DD HH:MM:SS" (KST)


@dataclass
class Candle:
    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


class MeritzClient:
    """계좌 1개 = 앱키 1개 = 클라이언트 1개."""

    min_interval = 0.12

    def __init__(self, app_key: str, app_secret: str, symbol: str = "SOXL", exchange: str = "AMEX",
                 base_url: str | None = None, timeout: float = 15, name: str = ""):
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.app_key, self.app_secret = app_key, app_secret
        self.symbol = symbol.upper()
        self.vendor = EXCHANGE_VENDOR.get(exchange.upper(), exchange)
        self.name = name
        self.timeout = timeout
        self._token: str | None = None
        self._token_exp = 0.0
        self._last_call = 0.0
        self._lock = threading.Lock()
        self.session = requests.Session()

    # -- 인증·요청 --------------------------------------------------------------
    def token(self) -> str:
        if self._token and time.time() < self._token_exp:
            return self._token
        r = self.session.post(
            self.base_url + TOKEN_PATH,
            data={"grant_type": "client_credentials", "client_id": self.app_key,
                  "client_secret": self.app_secret, "scope": "login"},
            headers={"content-type": "application/x-www-form-urlencoded"}, timeout=self.timeout)
        try:
            d = r.json()
        except ValueError:
            d = {}
        if r.status_code != 200 or "access_token" not in d:
            raise RuntimeError(f"토큰 발급 실패 (HTTP {r.status_code}) {_msg(d)}")
        self._token = d["access_token"]
        self._token_exp = time.time() + int(d.get("expires_in", 3600)) - 300
        return self._token

    def _request(self, method: str, path: str, *, params=None, json=None, _retry: int = 0):
        with self._lock:
            return self._request_locked(method, path, params=params, json=json, _retry=_retry)

    def _request_locked(self, method, path, *, params=None, json=None, _retry=0):
        wait = self.min_interval - (time.time() - self._last_call)
        if wait > 0:
            time.sleep(wait)
        headers = {"authorization": f"Bearer {self.token()}", "mac_address": mac_address(),
                   "content-type": "application/json; charset=utf-8"}
        r = self.session.request(method, self.base_url + path, params=params, json=json,
                                 headers=headers, timeout=self.timeout)
        self._last_call = time.time()
        try:
            body = r.json()
        except ValueError:
            body = r.text
        code = body.get("rsp_cd") if isinstance(body, dict) else None
        if code in TOKEN_DEAD and _retry == 0:
            self._token = None
            return self._request_locked(method, path, params=params, json=json, _retry=1)
        if code == RATE_LIMITED and _retry < 3:
            time.sleep(1.0)
            return self._request_locked(method, path, params=params, json=json, _retry=_retry + 1)
        return r.status_code, body

    def _query(self, path: str, params: dict) -> dict:
        status, body = self._request("GET", path, params=params)
        if not isinstance(body, dict) or body.get("rsp_cd") not in QUERY_OK:
            raise RuntimeError(_msg(body) or f"HTTP {status}")
        return body

    def _paged(self, path: str, params: dict, max_pages: int = 50) -> list[dict]:
        rows: list[dict] = []
        p = dict(params)
        for _ in range(max_pages):
            body = self._query(path, p)
            rows += _rows(body)
            if body.get("rsp_cd") != "5762" or not body.get("tr_cont_key"):
                break
            p = {**params, "tr_cont": "1", "tr_cont_key": body["tr_cont_key"]}
        return rows

    # -- 예약주문 -----------------------------------------------------------------
    def reserve_body(self, o: Reserve) -> dict:
        return {
            "ovrs_stck_symb_iscd": self.symbol,
            "ovrs_exch_vndr_idno": self.vendor,
            "rsev_aspr_tpcd": o.aspr,
            "odqt": str(int(o.qty)),
            "ovrs_stck_oder_prc": "0" if o.aspr == ASPR_MOC else str(Decimal(o.price).quantize(Decimal("0.01"))),
            "oder_rsev_cls_code": o.rsev_cls,
            "oder_rsev_hour_clcd": o.hour,
            "oder_sta_date": ymd(o.start),
            "oder_fin_date": ymd(o.end),
            "warn_cnfr_yn": "Y",
        }

    def reserve(self, o: Reserve) -> ReserveResult:
        body = self.reserve_body(o)
        try:
            status, resp = self._request("POST", RESERVE_PATH[o.side], json=body)
        except requests.Timeout:
            log.exception("RESERVE %s timeout req=%s", self.name, body)
            return ReserveResult(False, message="응답 없음", unknown=True)
        except Exception as e:
            log.exception("RESERVE %s failed req=%s", self.name, body)
            return ReserveResult(False, message=f"{type(e).__name__}: {e}")
        log.info("RESERVE %s req=%s status=%s resp=%s", self.name, body, status, resp)
        if status != 200 or not isinstance(resp, dict) or resp.get("rsp_cd") != ORDER_OK:
            return ReserveResult(False, message=_msg(resp) or f"HTTP {status}")
        row = (_rows(resp) or [{}])[0]
        warn = str(row.get("warn_cls_code", "0")).strip()
        if warn not in ("", "0"):
            return ReserveResult(False, message=f"미접수({warn}): {row.get('warn_msg') or ''}".strip())
        return ReserveResult(True, str(row.get("oder_rsev_mst_no", "")).strip(),
                             str(row.get("oder_rsev_mst_date") or row.get("rsev_acpt_date") or "").strip(),
                             resp.get("rsp_msg", ""))

    def reservations(self, start: date, end: date) -> list[Reservation]:
        """start~end 주문일 기준, 취소분 제외."""
        out = []
        for r in self._paged(RESERVED_PATH, {
                "iqry_sta_date": ymd(start), "iqry_fin_date": ymd(end), "seln_byov_clcd": "0",
                "iqry_cls_code": "1", "iqry_idnt_clcd": "1"}):
            sym = str(r.get("ovrs_stck_symb_iscd") or symbol_of(r.get("iscd"))).strip().upper()
            if sym != self.symbol or str(r.get("rsev_cncl_yn", "N")).upper() == "Y":
                continue
            out.append(Reservation(
                date=str(r.get("rsev_acpt_date", "")).strip(), no=str(r.get("rsev_acpt_srno", "")).strip(),
                side="SELL" if str(r.get("seln_byov_clcd")) == "1" else "BUY",
                aspr=str(r.get("rsev_aspr_tpcd", "")).strip(), rsev_cls=str(r.get("oder_rsev_cls_code", "")).strip(),
                price=D(r.get("ovrs_stck_oder_prc")), qty=D(r.get("rsev_qty") or r.get("odqt")),
                filled=D(r.get("acml_cntg_qty")), start=str(r.get("oder_sta_date", "")).strip(),
                end=str(r.get("oder_fin_date", "")).strip(),
                cancellable=str(r.get("cncl_able_yn", "N")).upper() == "Y"))
        return out

    def cancel_reservation(self, rdate: str, no: str) -> ReserveResult:
        body = {"oder_rsev_mst_date": rdate, "oder_rsev_mst_no": no}
        try:
            status, resp = self._request("POST", RESERVE_CANCEL_PATH, json=body)
        except requests.Timeout:
            return ReserveResult(False, message="응답 없음", unknown=True)
        except Exception as e:
            return ReserveResult(False, message=f"{type(e).__name__}: {e}")
        log.info("RESERVE_CANCEL %s req=%s status=%s resp=%s", self.name, body, status, resp)
        ok = status == 200 and isinstance(resp, dict) and resp.get("rsp_cd") in ("0000", "0001", "5620")
        return ReserveResult(ok, message=_msg(resp) or f"HTTP {status}")

    # -- 당일 발주된 주문 (기간잔량 취소 시 함께 취소) ------------------------------
    def open_orders_today(self) -> list[dict]:
        """오늘 발주돼 아직 미체결인 지정가 매수 (기간잔량 예약이 낸 주문 포함)."""
        rows = self._paged(TODAY_PATH, {"seln_byov_clcd": "2", "cntg_cls_code": "2"})
        return [r for r in rows if symbol_of(r.get("iscd") or r.get("ovrs_stck_symb_iscd")) == self.symbol
                and str(r.get("oder_rctf_cncl_cls_code", "0")).strip() in ("", "0")
                and D(r.get("ncnt_qty")) > 0]

    def cancel_order(self, row: dict) -> ReserveResult:
        """지정가 주문 취소 (원주문구분 01)."""
        body = {"oder_date": str(row.get("oder_date", "")).strip(),
                "orgl_oder_no": str(row.get("oder_no", "")).strip(),
                "oder_cls_code": "01", "odqt": str(int(D(row.get("ncnt_qty")))), "warn_cnfr_yn": "Y"}
        try:
            status, resp = self._request("POST", ORDER_CANCEL_PATH, json=body)
        except Exception as e:
            return ReserveResult(False, message=f"{type(e).__name__}: {e}", unknown=True)
        log.info("ORDER_CANCEL %s req=%s status=%s resp=%s", self.name, body, status, resp)
        row0 = (_rows(resp) or [{}])[0] if isinstance(resp, dict) else {}
        ok = (status == 200 and isinstance(resp, dict) and bool(row0.get("oder_no"))
              and str(row0.get("warn_cls_code", "0")).strip() in ("", "0"))
        return ReserveResult(ok, no=str(row0.get("oder_no", "")) or None, message=_msg(resp))

    # -- 체결 -----------------------------------------------------------------------
    def executions(self, start: date, end: date) -> list[Execution]:
        out = []
        for r in self._paged(HISTORY_PATH, {"oder_sta_date": ymd(start), "oder_fin_date": ymd(end),
                                            "seln_byov_clcd": "0", "cntg_cls_code": "1"}):
            qty = D(r.get("cntg_dqty"))
            if qty <= 0 or symbol_of(r.get("iscd")) != self.symbol:
                continue
            if str(r.get("oder_rctf_cncl_cls_code", "0")).strip() not in ("", "0"):
                continue
            px = D(r.get("cntg_crnc_prc"))
            out.append(Execution(
                key="-".join(str(r.get(k, "")).strip() for k in ("oder_date", "oder_no", "cntg_no")),
                side="BUY" if str(r.get("seln_byov_clcd")) == "2" else "SELL",
                order_price=D(r.get("ovrs_stck_oder_prc")), aspr=str(r.get("aspr_type_code", "")).strip(),
                qty=qty, price=px, amount=D(r.get("cntg_camt")) or qty * px,
                filled_at=str(r.get("cntg_ymdh", "")).strip()))
        return out

    # -- 잔고 -----------------------------------------------------------------------
    def holding_qty(self) -> Decimal:
        rows = [r for r in self._paged(HOLDINGS_PATH, {})
                if str(r.get("ovrs_stck_symb_iscd", "")).strip().upper() == self.symbol]
        for r in rows:
            v = str(r.get("ovrs_exch_vndr_idno") or "").strip()
            if v:
                self.vendor = v      # 잔고에 찍힌 실제 거래소 코드 우선 (meritz-bot IGW50002 대응)
        return sum((D(r.get("rmnd_dqty")) for r in rows), Decimal(0))

    def cash_usd(self) -> Decimal:
        est = self._query(ESTIMATE_PATH, {"intg_marg_iqry_yn": "N"})
        usd = [r for r in _rows(est) if r.get("crcd") == "USD"]
        return D(usd[0].get("oder_crnc_oder_able_camt")) if usd else Decimal(0)

    # -- 일봉 -----------------------------------------------------------------------
    def daily_candles(self, symbol: str, market: str, start: date, end: date) -> list[Candle]:
        """market: OQ(나스닥) / AX(아멕스) / NY(뉴욕). 수정주가."""
        params = {"mrkt_div_code": "OV", "mrkt_cls_code": market, "iscd": symbol, "dely_rltm_cls_code": "0",
                  "mod_stpr_cls_code": "0", "from": ymd(start), "to": ymd(end)}
        rows, p = [], dict(params)
        for _ in range(50):
            status, body = self._request("GET", CANDLES_PATH, params=p)
            page = _rows(body)
            if not page and not rows:
                raise RuntimeError(_msg(body) or f"HTTP {status}")
            rows += page
            if str(body.get("tr_cont", "0")).strip() != "1" or not body.get("tr_cont_key"):
                break
            p = {**params, "tr_cont": "1", "tr_cont_key": body["tr_cont_key"]}
        out = {}
        for r in rows:
            ds = str(r.get("date", "")).strip()
            if len(ds) != 8:
                continue
            day = date(int(ds[:4]), int(ds[4:6]), int(ds[6:]))
            out[day] = Candle(day, D(r.get("oprc")), D(r.get("hprc")), D(r.get("lprc")), D(r.get("prpr")))
        return [out[k] for k in sorted(out)]
