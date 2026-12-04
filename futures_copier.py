import base64
import hashlib
import json
import os
import re
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
import urllib.error
from collections import deque

# Canonical Futures root contract mappings (auto-matches any contract month e.g. MGCM6, MGCZ6, MGC1!)
DEFAULT_FUTURES_ROOT_MAP = {
    "MGC": {"mt5_symbol": "XAUUSD", "lot_per_contract": 0.10},
    "GC":  {"mt5_symbol": "XAUUSD", "lot_per_contract": 1.00},
    "MNQ": {"mt5_symbol": "US100.cash", "lot_per_contract": 0.10},
    "NQ":  {"mt5_symbol": "US100.cash", "lot_per_contract": 1.00},
    "MES": {"mt5_symbol": "US500.cash", "lot_per_contract": 0.10},
    "ES":  {"mt5_symbol": "US500.cash", "lot_per_contract": 1.00},
    "MYM": {"mt5_symbol": "US30.cash", "lot_per_contract": 0.10},
    "YM":  {"mt5_symbol": "US30.cash", "lot_per_contract": 1.00},
    "MBT": {"mt5_symbol": "BTCUSD", "lot_per_contract": 0.10},
    "BTC": {"mt5_symbol": "BTCUSD", "lot_per_contract": 1.00},
}

_FUTURES_CONTRACT_RE = re.compile(r"^([A-Z0-9]{2,4}?)(?:[FGHJKMNQUVXZ]\d{1,2}|[12]!)$")


def extract_futures_root(symbol: str) -> str:
    """
    Extract canonical root symbol from a futures contract ticker.
    Examples: 'MGCM6' -> 'MGC', 'MNQZ26' -> 'MNQ', 'MGC1!' -> 'MGC'.
    Returns empty string if symbol does not match futures contract pattern.
    """
    s = (symbol or "").strip().upper()
    m = _FUTURES_CONTRACT_RE.match(s)
    if m and m.group(1) in DEFAULT_FUTURES_ROOT_MAP:
        return m.group(1)
    if s in DEFAULT_FUTURES_ROOT_MAP:
        return s
    return ""


# ---------------------------------------------------------------------------
# Automatic front-month (rollover) resolution
# ---------------------------------------------------------------------------
# A whitelist target_symbol may be a root ("MNQ") or continuous ticker ("MNQ1!") instead of a
# dated contract ("MNQZ6"). It is resolved to the currently traded contract at order time:
#   1. A roll calendar picks the liquid contract (volume rolls happen before expiry).
#   2. When a Tradovate token is available, the contract list from /contract/suggest
#      confirms the contract is listed (cached, refreshed in the background).
MONTH_CODES = "FGHJKMNQUVXZ"
_DATED_CONTRACT_RE = re.compile(r"^([A-Z0-9]{2,4}?)([FGHJKMNQUVXZ])(\d{1,2})$")
_CONTINUOUS_RE = re.compile(r"^([A-Z0-9]{2,4}?)1!$")

# Roll schedule per root: "quarterly" (equity index), "gold" (G/J/M/Q/V/Z), "monthly" (bitcoin)
_ROLL_SCHEDULE = {
    "MNQ": "quarterly", "NQ": "quarterly", "MES": "quarterly", "ES": "quarterly",
    "MYM": "quarterly", "YM": "quarterly",
    "MGC": "gold", "GC": "gold",
    "MBT": "monthly", "BTC": "monthly",
}
_SCHEDULE_MONTHS = {
    "quarterly": [3, 6, 9, 12],
    "gold": [2, 4, 6, 8, 10, 12],
    "monthly": list(range(1, 13)),
}

FRONT_MONTH_LIST_TTL_SEC = 6 * 3600
FRONT_MONTH_FAIL_TTL_SEC = 300
front_month_lock = threading.Lock()
tradovate_front_month_cache = {}   # {root: {"front": str, "names": [..], "fetched_at": ts, "token_fp": str, "failed": bool}}
tradovate_contract_list_cache = tradovate_front_month_cache  # backward-compatible alias


def _nth_weekday(year: int, month: int, weekday: int, n: int):
    import datetime as _dt
    d = _dt.date(year, month, 1)
    offset = (weekday - d.weekday()) % 7
    return d + _dt.timedelta(days=offset + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int):
    import calendar as _cal
    import datetime as _dt
    last = _dt.date(year, month, _cal.monthrange(year, month)[1])
    return last - _dt.timedelta(days=(last.weekday() - weekday) % 7)


def _roll_date(schedule: str, year: int, month: int):
    """Date on/after which the contract (year, month) is no longer the traded front month."""
    import calendar as _cal
    import datetime as _dt
    if schedule == "quarterly":
        # CME equity index roll: 8 days before expiry (3rd Friday of the contract month)
        return _nth_weekday(year, month, 4, 3) - _dt.timedelta(days=8)
    if schedule == "gold":
        # COMEX gold: roll ~4 days before first notice day (end of the month before delivery)
        py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
        return _dt.date(py, pm, _cal.monthrange(py, pm)[1]) - _dt.timedelta(days=4)
    # CME bitcoin: monthly, expires last Friday of the contract month; roll 3 days before
    return _last_weekday(year, month, 4) - _dt.timedelta(days=3)


def _contract_name(root: str, year: int, month: int) -> str:
    return f"{root}{MONTH_CODES[month - 1]}{year % 10}"


def _contract_sort_key(name: str, root: str, ref_year: int):
    m = _DATED_CONTRACT_RE.match(name)
    if not m or m.group(1) != root:
        return None
    month = MONTH_CODES.index(m.group(2)) + 1
    digits = m.group(3)
    if len(digits) == 2:
        year = 2000 + int(digits)
    else:
        year = ref_year - (ref_year % 10) + int(digits)
        if year < ref_year - 1:
            year += 10
    return (year, month)


def resolve_front_month_calendar(root: str, today=None) -> str:
    """Return the liquid front-month contract for a root using its roll calendar (e.g. 'MNQ' -> 'MNQZ6')."""
    import datetime as _dt
    root = (root or "").strip().upper()
    schedule = _ROLL_SCHEDULE.get(root)
    if not schedule:
        return ""
    if today is None:
        # Futures trade on US Central time; UTC-6 is close enough for a date-level decision
        today = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=6)).date()
    months = _SCHEDULE_MONTHS[schedule]
    year = today.year
    for _ in range(3):
        for month in months:
            if today < _roll_date(schedule, year, month):
                return _contract_name(root, year, month)
        year += 1
    return ""


def _pick_tradovate_token(futures_cfg: dict):
    """Return (env, token) from any configured Tradovate login (enabled targets first, then other targets, then Master)."""
    cfg = futures_cfg or {}
    targets = [t for t in (cfg.get("targets") or []) if isinstance(t, dict)]
    candidates = [t.get("tradovate") or {} for t in targets if t.get("enabled", True)]
    candidates += [t.get("tradovate") or {} for t in targets if not t.get("enabled", True)]
    candidates.append((cfg.get("master_source") or {}).get("tradovate_master") or {})
    candidates.append(cfg.get("tradovate") or {})
    for tv in candidates:
        tok = (tv.get("access_token") or "").strip() if isinstance(tv, dict) else ""
        if tok and tok != "••••••••":
            return tv.get("env", "demo"), tok
    return None, None


def fetch_tradovate_front_month_info(root: str, env: str, token: str) -> dict:
    """
    Query Tradovate /v1/contract/suggest and /v1/contractMaturity/items to find:
      - 'front': exact contract flagged with isFront == True by Tradovate (or '' if none flagged)
      - 'names': all active dated contracts for this root in Tradovate suggest order
    """
    clean_tok = sanitize_tradovate_token(token)
    base_url = "https://live.tradovateapi.com/v1" if env == "live" else "https://demo.tradovateapi.com/v1"
    headers = {"Authorization": f"Bearer {clean_tok}", "Accept": "application/json"}
    req = urllib.request.Request(
        f"{base_url}/contract/suggest?t={urllib.parse.quote(root)}&l=12",
        headers=headers,
        method="GET"
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))

    candidates = []
    names = []
    direct_front = ""
    for c in data if isinstance(data, list) else []:
        if not isinstance(c, dict):
            continue
        name = str(c.get("name") or "").strip().upper()
        m = _DATED_CONTRACT_RE.match(name)
        if not m or m.group(1) != root:
            continue
        if str(c.get("status") or "").lower() in ("expired", "inactive"):
            continue
        names.append(name)
        candidates.append(c)
        if not direct_front and c.get("isFront") is True:
            direct_front = name

    front = direct_front
    maturity_to_name = {}
    for c in candidates:
        try:
            m_id = int(c.get("contractMaturityId") or 0)
        except (TypeError, ValueError):
            m_id = 0
        if m_id > 0 and m_id not in maturity_to_name:
            maturity_to_name[m_id] = str(c.get("name") or "").strip().upper()

    if not front and maturity_to_name:
        ids_param = ",".join(str(i) for i in maturity_to_name.keys())
        m_req = urllib.request.Request(
            f"{base_url}/contractMaturity/items?ids={urllib.parse.quote(ids_param, safe=',')}",
            headers=headers,
            method="GET"
        )
        try:
            with urllib.request.urlopen(m_req, timeout=5) as m_resp:
                m_items = json.loads(m_resp.read().decode("utf-8"))
            for item in m_items if isinstance(m_items, list) else []:
                if isinstance(item, dict) and item.get("isFront") is True:
                    hit_name = maturity_to_name.get(int(item.get("id") or 0))
                    if hit_name:
                        front = hit_name
                        break
        except Exception:
            # If /contractMaturity/items fails, still keep 'names' from /contract/suggest
            pass

    return {"front": front, "names": names}


def fetch_tradovate_contract_names(root: str, env: str, token: str) -> list:
    """Backward-compatible helper returning listed contract names from Tradovate."""
    return fetch_tradovate_front_month_info(root, env, token)["names"]


def resolve_front_month_via_tradovate(root: str, futures_cfg: dict, log_fn=None) -> str:
    """
    Resolve the active front-month contract for `root` via Tradovate's official API
    (/contract/suggest + /contractMaturity/items isFront), updating `tradovate_front_month_cache`.
    Returns the front-month contract ticker (e.g. 'MNQH7') or '' if unavailable.
    """
    root = (root or "").strip().upper()
    if not root:
        return ""
    env, tok = _pick_tradovate_token(futures_cfg)
    if not tok:
        return ""
    tok_fp = _token_fingerprint(tok)
    try:
        info = fetch_tradovate_front_month_info(root, env, tok)
    except Exception as e:
        with front_month_lock:
            tradovate_front_month_cache[root] = {
                "front": "", "names": [], "fetched_at": time.time(), "token_fp": tok_fp, "failed": True
            }
        if log_fn:
            log_fn("WARN", f"Front-month lookup for {root} via Tradovate failed (using roll calendar): {e}")
        return ""

    front = info.get("front") or ""
    names = info.get("names") or []
    if not front and not names:
        with front_month_lock:
            tradovate_front_month_cache[root] = {
                "front": "", "names": [], "fetched_at": time.time(), "token_fp": tok_fp, "failed": True
            }
        return ""

    with front_month_lock:
        tradovate_front_month_cache[root] = {
            "front": front, "names": names, "fetched_at": time.time(), "token_fp": tok_fp, "failed": False
        }
    return front or (names[0] if names else "")


def refresh_tradovate_contract_list(root: str, futures_cfg: dict, log_fn=None) -> bool:
    """Fetch and cache the front-month / listed contracts for a root. Returns True on success."""
    return bool(resolve_front_month_via_tradovate(root, futures_cfg, log_fn=log_fn))


def auto_futures_root(symbol: str) -> str:
    """Return the root if symbol is an auto-rollover ticker ('MNQ', 'MNQ1!'), else ''."""
    s = (symbol or "").strip().upper()
    if s in _ROLL_SCHEDULE:
        return s
    m = _CONTINUOUS_RE.match(s)
    if m and m.group(1) in _ROLL_SCHEDULE:
        return m.group(1)
    return ""


def resolve_active_futures_symbol(symbol: str, futures_cfg: dict = None, today=None, allow_network: bool = True) -> dict:
    """
    Resolve a whitelist target symbol to a tradable dated contract.
    Dated contracts ('MNQZ6') pass through unchanged; 'MNQ' / 'MNQ1!' resolve to the current front month:
      1. Primary: Tradovate API (/contract/suggest + /contractMaturity/items isFront == True), cached for 6h.
      2. Fallback: CME/COMEX roll calendar (validated against Tradovate listed names when available).
    """
    raw = (symbol or "").strip()
    root = auto_futures_root(raw)
    if not root:
        return {"symbol": raw, "auto": False, "source": "fixed"}

    now = time.time()
    _, tok = _pick_tradovate_token(futures_cfg) if futures_cfg is not None else (None, None)
    tok_fp = _token_fingerprint(tok) if tok else ""

    with front_month_lock:
        cached = dict(tradovate_front_month_cache.get(root) or {})

    if allow_network and tok:
        ttl = FRONT_MONTH_FAIL_TTL_SEC if cached.get("failed") else FRONT_MONTH_LIST_TTL_SEC
        token_changed = bool(cached.get("token_fp")) and cached.get("token_fp") != tok_fp
        if not cached or token_changed or (now - float(cached.get("fetched_at") or 0)) > ttl:
            resolve_front_month_via_tradovate(root, futures_cfg)
            with front_month_lock:
                cached = dict(tradovate_front_month_cache.get(root) or {})

    # Compute roll-calendar contract first (accounts for COMEX Gold First Notice Date, CME roll windows, etc.)
    contract = resolve_front_month_calendar(root, today=today)
    source = "calendar"
    ref_year = (today.year if today else time.gmtime().tm_year)
    cal_key = _contract_sort_key(contract, root, ref_year) if contract else None

    # Tier 1: Official Tradovate isFront designation — only accept if it is NOT behind the roll calendar
    # (e.g. COMEX Gold MGCZ6 stays isFront=True until late Dec expiration even after Nov 30 First Notice Date)
    tv_front = cached.get("front") or ""
    if tv_front and today is None:
        tv_key = _contract_sort_key(tv_front, root, ref_year)
        if tv_key and (cal_key is None or tv_key >= cal_key):
            return {"symbol": tv_front, "auto": True, "root": root, "source": "tradovate_api"}

    # Tier 2: Roll calendar (+ confirmation against Tradovate listed contracts if cached)
    names = cached.get("names") or []
    if names:
        if contract in names:
            source = "calendar+tradovate"
        else:
            keyed = sorted(
                (k, n) for n in names for k in [_contract_sort_key(n, root, ref_year)] if k
            )
            later = [n for k, n in keyed if cal_key is None or k >= cal_key]
            if later or keyed:
                contract = (later or [keyed[-1][1]])[0]
                source = "tradovate"
    return {"symbol": contract or raw, "auto": True, "root": root, "source": source}


def get_resolved_whitelist_contracts(futures_cfg: dict, allow_network: bool = False) -> dict:
    """Map each auto-rollover whitelist target symbol to its currently resolved contract (for the Web UI)."""
    out = {}
    for rule in ((futures_cfg or {}).get("whitelist_rules") or {}).values():
        if not isinstance(rule, dict):
            continue
        tgt = (rule.get("target_symbol") or "").strip()
        if tgt and tgt not in out and auto_futures_root(tgt):
            res = resolve_active_futures_symbol(tgt, futures_cfg, allow_network=allow_network)
            out[tgt] = {"contract": res["symbol"], "source": res["source"]}
    return out


def refresh_whitelist_front_months(futures_cfg: dict, log_fn=None):
    """Synchronously refresh Tradovate front-month cache for every auto-rollover root in use."""
    roots = {
        auto_futures_root((r or {}).get("target_symbol", ""))
        for r in ((futures_cfg or {}).get("whitelist_rules") or {}).values() if isinstance(r, dict)
    }
    for root in sorted(r for r in roots if r):
        resolve_front_month_via_tradovate(root, futures_cfg, log_fn=log_fn)

# Shared state for Futures Copier (Lucid Trading, Topstep, Apex, etc.) & External/Tradovate Master
lucid_lock = threading.Lock()
lucid_open_tickets = {}           # Primary/legacy ticket state: {ticket: {...}}
target_open_tickets = {}          # Per-target ticket state: {target_id: {ticket: {...}}}
lucid_dispatched_orders = deque(maxlen=100)    # 6-key dict for backward-compatible assertions
futures_dispatched_orders = deque(maxlen=100)  # Enriched dict with target_id & target_name

external_master_lock = threading.Lock()
external_master_positions = {}    # {ticket: {"ticket": int, "symbol": str, "type": int, "volume": float, ...}}
tradovate_ws_positions = {}       # {pos_id: raw_position_entity_dict}
tradovate_ws_status = {
    "connected": False,
    "last_event_at": 0.0,
    "env": "",
    "mode": "websocket"
}


# Per-account Tradovate token health (in-memory only, never persisted to config).
# Keyed by target id, or MASTER_TOKEN_KEY for the Tradovate Master.
MASTER_TOKEN_KEY = "__master__"
tradovate_token_status_lock = threading.Lock()
tradovate_token_status = {}  # {key: {"status", "last_renewed_at", "last_checked_at", "last_error", "token_fp"}}


def _token_fingerprint(token: str) -> str:
    """Short non-reversible fingerprint so status can be invalidated when the token changes."""
    tok = (token or "").strip()
    if not tok:
        return ""
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()[:16]


def record_tradovate_token_status(key: str, token: str, status: str, error: str = ""):
    """Record token health for a target id (or MASTER_TOKEN_KEY)."""
    if not key:
        return
    now = time.time()
    with tradovate_token_status_lock:
        entry = dict(tradovate_token_status.get(key, {}))
        entry["status"] = status
        entry["last_checked_at"] = now
        entry["token_fp"] = _token_fingerprint(token)
        if status == "active":
            entry["last_renewed_at"] = now
            entry["last_error"] = ""
        else:
            entry["last_error"] = str(error or "")[:300]
        tradovate_token_status[key] = entry


def get_tradovate_token_status(key: str, token: str) -> dict:
    """Return public token status for display. Unknown if never checked or token changed since."""
    tok = (token or "").strip()
    if not tok:
        return {"status": "missing", "last_renewed_at": 0.0, "last_checked_at": 0.0, "last_error": ""}
    with tradovate_token_status_lock:
        entry = dict(tradovate_token_status.get(key, {}))
    if not entry or entry.get("token_fp") != _token_fingerprint(tok):
        return {"status": "unknown", "last_renewed_at": 0.0, "last_checked_at": 0.0, "last_error": ""}
    return {
        "status": entry.get("status", "unknown"),
        "last_renewed_at": float(entry.get("last_renewed_at") or 0.0),
        "last_checked_at": float(entry.get("last_checked_at") or 0.0),
        "last_error": entry.get("last_error", ""),
    }


def _is_auth_error(exc: Exception) -> bool:
    if isinstance(exc, urllib.error.HTTPError) and exc.code in (401, 403):
        return True
    msg = str(exc)
    return "401" in msg or "403" in msg or "Unauthorized" in msg


def reset_futures_runtime_state():
    """Clear in-memory open tickets and dispatched order history (used by unit tests)."""
    with tradovate_token_status_lock:
        tradovate_token_status.clear()
    with front_month_lock:
        tradovate_contract_list_cache.clear()
    with lucid_lock:
        lucid_open_tickets.clear()
        target_open_tickets.clear()
        lucid_dispatched_orders.clear()
        futures_dispatched_orders.clear()
    with external_master_lock:
        external_master_positions.clear()
        tradovate_ws_positions.clear()
        tradovate_ws_status["connected"] = False
        tradovate_ws_status["last_event_at"] = 0.0


def get_default_futures_config() -> dict:
    """Return default Multi-Prop Futures Copier & Universal Master Source configuration."""
    return {
        "enabled": False,
        "mode": "webhook",
        "webhook_url": "",
        "webhook_secret": "",
        "tradovate": {
            "env": "demo",
            "username": "",
            "password": "",
            "account_spec": "",
            "account_id": 0,
            "access_token": "",
            "cid": 0,
            "sec": ""
        },
        "targets": [
            {
                "id": "lucid_main",
                "name": "Lucid Trading 50K",
                "prop_firm": "Lucid Trading",
                "enabled": True,
                "scale": 1.0,
                "mode": "webhook",
                "webhook_format": "standard",
                "webhook_url": "",
                "webhook_secret": "",
                "tradovate": {
                    "env": "demo",
                    "username": "",
                    "password": "",
                    "account_spec": "",
                    "account_id": 0,
                    "access_token": ""
                }
            },
            {
                "id": "tradeify_main",
                "name": "Tradeify 50K (Tradovate)",
                "prop_firm": "Tradeify",
                "enabled": False,
                "scale": 1.0,
                "mode": "tradovate",
                "webhook_format": "standard",
                "webhook_url": "",
                "webhook_secret": "",
                "tradovate": {
                    "env": "demo",
                    "username": "",
                    "password": "",
                    "account_spec": "",
                    "account_id": 0,
                    "access_token": ""
                }
            },
            {
                "id": "topstep_main",
                "name": "Topstep 50K (TopstepX / Tradovate)",
                "prop_firm": "Topstep",
                "enabled": False,
                "scale": 1.0,
                "mode": "webhook",
                "webhook_format": "standard",
                "webhook_url": "",
                "webhook_secret": "",
                "tradovate": {
                    "env": "demo",
                    "username": "",
                    "password": "",
                    "account_spec": "",
                    "account_id": 0,
                    "access_token": ""
                }
            }
        ],
        "master_source": {
            "mode": "hybrid",
            "webhook_secret": "",
            "tradovate_master": {
                "enabled": False,
                "env": "demo",
                "account_spec": "",
                "account_id": 0,
                "access_token": ""
            },
            "reverse_map": {
                "MGCZ6": {"mt5_symbol": "XAUUSD", "lot_per_contract": 0.10},
                "GCZ6": {"mt5_symbol": "XAUUSD", "lot_per_contract": 1.00},
                "MNQZ6": {"mt5_symbol": "US100.cash", "lot_per_contract": 0.10},
                "NQZ6": {"mt5_symbol": "US100.cash", "lot_per_contract": 1.00},
                "MBTZ6": {"mt5_symbol": "BTCUSD", "lot_per_contract": 0.10}
            }
        },
        "whitelist_rules": {
            "XAUUSD247": {"target_symbol": "MGC", "sizing_mode": "multiplier", "multiplier": 2.5, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 20},
            "XAUUSD.tv": {"target_symbol": "MGC", "sizing_mode": "multiplier", "multiplier": 250.0, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 20},
            "XAUUSD.a": {"target_symbol": "MGC", "sizing_mode": "multiplier", "multiplier": 10.0, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 20},
            "XAUUSD": {"target_symbol": "MGC", "sizing_mode": "fixed", "multiplier": 10.0, "fixed_contracts": 2, "min_contracts": 1, "max_contracts": 20},
            "NAS100.r": {"target_symbol": "MNQ", "sizing_mode": "multiplier", "multiplier": 10.0, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 20},
            "NAS100.a": {"target_symbol": "MNQ", "sizing_mode": "multiplier", "multiplier": 10.0, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 20},
            "NAS100": {"target_symbol": "MNQ", "sizing_mode": "multiplier", "multiplier": 10.0, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 20},
            "US100.cash": {"target_symbol": "MNQ", "sizing_mode": "multiplier", "multiplier": 10.0, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 20},
            "BTCUSD": {"target_symbol": "MBT", "sizing_mode": "multiplier", "multiplier": 10.0, "fixed_contracts": 1, "min_contracts": 1, "max_contracts": 10}
        }
    }


def normalize_futures_config(data: dict) -> dict:
    """Ensure loaded futures/lucid config has all multi-target and master_source fields populated."""
    defaults = get_default_futures_config()
    if not isinstance(data, dict):
        return defaults

    cfg = json.loads(json.dumps(data))
    cfg.setdefault("enabled", False)
    cfg.setdefault("mode", "webhook")
    cfg.setdefault("webhook_url", "")
    cfg.setdefault("webhook_secret", "")
    cfg.setdefault("tradovate", defaults["tradovate"])
    cfg.setdefault("whitelist_rules", defaults["whitelist_rules"])

    # Normalize master_source
    ms = cfg.setdefault("master_source", {})
    def_ms = defaults["master_source"]
    ms.setdefault("mode", def_ms["mode"])
    ms.setdefault("webhook_secret", def_ms["webhook_secret"])
    tv_m = ms.setdefault("tradovate_master", {})
    for k, v in def_ms["tradovate_master"].items():
        tv_m.setdefault(k, v)
    ms.setdefault("reverse_map", def_ms["reverse_map"])

    # Normalize targets list (if legacy single-target config, seed first target from top-level fields)
    targets = cfg.get("targets")
    if not isinstance(targets, list) or len(targets) == 0:
        cfg["targets"] = [
            {
                "id": "lucid_main",
                "name": "Lucid Trading",
                "prop_firm": "Lucid Trading",
                "enabled": True,
                "scale": 1.0,
                "mode": cfg.get("mode", "webhook"),
                "webhook_url": cfg.get("webhook_url", ""),
                "webhook_secret": cfg.get("webhook_secret", ""),
                "tradovate": dict(cfg.get("tradovate", defaults["tradovate"]))
            }
        ]
    else:
        for idx, t in enumerate(targets):
            if not isinstance(t, dict):
                continue
            t.setdefault("id", f"futures_target_{idx + 1}")
            t.setdefault("name", f"Futures Account #{idx + 1}")
            t.setdefault("prop_firm", "Lucid Trading")
            t.setdefault("enabled", True)
            t.setdefault("scale", 1.0)
            t.setdefault("mode", "webhook")
            t.setdefault("webhook_format", "standard")
            t.setdefault("webhook_url", "")
            t.setdefault("webhook_secret", "")
            tv = t.setdefault("tradovate", {})
            for k, v in defaults["tradovate"].items():
                tv.setdefault(k, v)

    # Keep top-level legacy fields synced with the first target for backward compatibility
    first = cfg["targets"][0]
    cfg["mode"] = first.get("mode", cfg.get("mode", "webhook"))
    cfg["webhook_url"] = first.get("webhook_url", cfg.get("webhook_url", ""))
    cfg["webhook_secret"] = first.get("webhook_secret", cfg.get("webhook_secret", ""))
    cfg["tradovate"] = dict(first.get("tradovate", cfg.get("tradovate", {})))
    return cfg


def mask_futures_data(data: dict) -> dict:
    """Mask sensitive secrets/passwords/tokens in Futures config before returning to Web UI."""
    masked = normalize_futures_config(data)
    if masked.get("webhook_secret"):
        masked["webhook_secret"] = "••••••••"
    tv = masked.get("tradovate", {})
    if isinstance(tv, dict):
        if tv.get("password"):
            tv["password"] = "••••••••"
        if tv.get("access_token"):
            tv["access_token"] = "••••••••"
        if tv.get("sec"):
            tv["sec"] = "••••••••"

    for t in masked.get("targets", []):
        if t.get("webhook_secret"):
            t["webhook_secret"] = "••••••••"
        t_tv = t.get("tradovate", {})
        if isinstance(t_tv, dict):
            # Read-only health info for the Web UI (stripped again on save)
            t["token_status"] = get_tradovate_token_status(t.get("id", ""), t_tv.get("access_token", ""))
            if t_tv.get("password"):
                t_tv["password"] = "••••••••"
            if t_tv.get("access_token"):
                t_tv["access_token"] = "••••••••"
            if t_tv.get("sec"):
                t_tv["sec"] = "••••••••"

    ms = masked.get("master_source", {})
    if ms.get("webhook_secret"):
        ms["webhook_secret"] = "••••••••"
    tv_m = ms.get("tradovate_master", {})
    if isinstance(tv_m, dict):
        tv_m["token_status"] = get_tradovate_token_status(MASTER_TOKEN_KEY, tv_m.get("access_token", ""))
        if tv_m.get("access_token"):
            tv_m["access_token"] = "••••••••"

    with lucid_lock:
        masked["open_tickets"] = dict(lucid_open_tickets)
    # Read-only: current contract for auto-rollover whitelist symbols (e.g. {"MNQ": {"contract": "MNQZ6"}})
    masked["resolved_contracts"] = get_resolved_whitelist_contracts(normalize_futures_config(data))
    return masked


def get_enabled_targets(futures_cfg: dict) -> list:
    """Return list of enabled target account dicts when futures copier is enabled."""
    if not futures_cfg or not futures_cfg.get("enabled", False):
        return []
    cfg = normalize_futures_config(futures_cfg)
    return [t for t in cfg.get("targets", []) if t.get("enabled", True)]


def calculate_futures_order(src_symbol: str, src_lot: float, futures_cfg: dict, scale: float = 1.0):
    """
    Evaluate strict whitelist for Futures copying and return (target_symbol, integer_contracts) or None.
    Also supports direct Futures-to-Futures pass-through when Master is TradingView/Tradovate (e.g. MNQZ6 -> MNQZ6).
    """
    rules = futures_cfg.get("whitelist_rules", {})
    rule = rules.get(src_symbol)
    if rule:
        target_symbol = (rule.get("target_symbol") or "").strip()
        if not target_symbol:
            return None
        sizing_mode = rule.get("sizing_mode", "multiplier")
        if sizing_mode == "fixed":
            raw_qty = float(rule.get("fixed_contracts", 1)) * float(scale)
        else:
            raw_qty = float(src_lot) * float(rule.get("multiplier", 1.0)) * float(scale)
        min_c = max(1, int(rule.get("min_contracts", 1)))
        max_c = max(min_c, int(rule.get("max_contracts", 50)))
        contracts = max(min_c, min(max_c, int(round(raw_qty))))
        # 'MNQ' / 'MNQ1!' -> current front month (e.g. 'MNQZ6'); dated contracts pass through
        target_symbol = resolve_active_futures_symbol(target_symbol, futures_cfg)["symbol"]
        return target_symbol, contracts

    # Check if src_symbol is ALREADY a whitelisted target futures contract or in master_source.reverse_map
    rev_map = futures_cfg.get("master_source", {}).get("reverse_map", {})
    whitelisted_contracts = {r.get("target_symbol") for r in rules.values() if isinstance(r, dict) and r.get("target_symbol")}
    if src_symbol in rev_map or src_symbol in whitelisted_contracts or extract_futures_root(src_symbol):
        contracts = max(1, int(round(float(src_lot) * float(scale))))
        # A continuous Master ticker (e.g. TradingView 'MNQ1!') cannot be ordered on Tradovate as-is
        return resolve_active_futures_symbol(src_symbol, futures_cfg)["symbol"], contracts

    return None


def resolve_reverse_futures_to_mt5(src_symbol: str, src_volume: float, futures_cfg: dict, symbol_map: dict):
    """
    If the Master order originated on a Futures symbol (e.g. MGCZ6, MGCM6, MGC1!, MNQZ6 on TradingView/Tradovate),
    convert it to the corresponding MT5 CFD symbol and CFD lot size using master_source.reverse_map
    or canonical root prefix matching (MGC*, GC*, MNQ*, NQ*, MES*, ES*, MYM*, YM*, MBT*).
    Returns (mapped_cfd_symbol, base_cfd_lot, is_reverse_mapped).
    """
    if src_symbol in symbol_map:
        return symbol_map[src_symbol], float(src_volume), False

    rev_map = (futures_cfg or {}).get("master_source", {}).get("reverse_map", {})
    entry = rev_map.get(src_symbol)

    if not entry:
        root = extract_futures_root(src_symbol)
        if root:
            # First check if user customized any contract with the same root in reverse_map
            for k, v in rev_map.items():
                if isinstance(v, dict) and extract_futures_root(k) == root:
                    entry = v
                    break
            if not entry:
                entry = DEFAULT_FUTURES_ROOT_MAP.get(root)

    if entry:
        mt5_sym = (entry.get("mt5_symbol") or src_symbol).strip()
        # Allow SYMBOL_MAP to further map the canonical CFD symbol if desired
        final_sym = symbol_map.get(mt5_sym, mt5_sym)
        lot_per_contract = float(entry.get("lot_per_contract", 0.10) or 0.10)
        cfd_lot = max(0.01, round(float(src_volume) * lot_per_contract, 2))
        return final_sym, cfd_lot, True

    return src_symbol, float(src_volume), False


def format_webhook_payload(order_payload: dict, target_cfg: dict) -> dict:
    """
    Format outgoing webhook JSON body according to target_cfg['webhook_format']:
      - 'standard': {"event", "ticket", "src_symbol", "symbol", "action", "quantity", ["secret"]}
      - 'traderspost': {"ticker", "action": "buy"|"sell"|"exit", ["quantity"], ["secret"]}
      - 'pickmytrade': {"symbol", "data": "buy"|"sell"|"close", "quantity", "account_name", ["token"]}
    """
    fmt = (target_cfg.get("webhook_format") or "standard").strip().lower()
    secret = (target_cfg.get("webhook_secret") or "").strip()
    event = str(order_payload.get("event", "OPEN")).upper()
    symbol = str(order_payload.get("symbol", "")).strip()
    action = str(order_payload.get("action", "Buy")).strip()
    qty = int(order_payload.get("quantity", 1))

    if fmt == "traderspost":
        if event == "CLOSE":
            body = {"ticker": symbol, "action": "exit"}
        else:
            body = {"ticker": symbol, "action": action.lower(), "quantity": qty}
        if secret:
            body["secret"] = secret
        return body

    if fmt == "pickmytrade":
        tv_spec = (target_cfg.get("tradovate", {}).get("account_spec") or "").strip()
        acc_name = tv_spec or (target_cfg.get("name") or "").strip()
        body = {
            "symbol": symbol,
            "data": "close" if event == "CLOSE" else action.lower(),
            "quantity": qty,
            "account_name": acc_name
        }
        if secret:
            body["token"] = secret
        return body

    body = dict(order_payload)
    if secret:
        body["secret"] = secret
    return body


def sanitize_tradovate_token(raw_input: str) -> str:
    """
    Clean a user-pasted Tradovate token string:
      - If a full JSON object (e.g. from localStorage 'api_authenticator_state') is pasted,
        extract 'token' or 'accessToken' (or nested userData.accessToken).
      - Strip 'Authorization:', 'Bearer ', surrounding quotes ('"' or "'"), and whitespace.
    """
    s = (raw_input or "").strip()
    if not s:
        return ""
    if s.startswith("{") and s.endswith("}"):
        try:
            obj = json.loads(s)
            if isinstance(obj, dict):
                extracted = (
                    obj.get("token")
                    or obj.get("accessToken")
                    or obj.get("access_token")
                    or (obj.get("userData", {}) if isinstance(obj.get("userData"), dict) else {}).get("accessToken")
                    or (obj.get("userData", {}) if isinstance(obj.get("userData"), dict) else {}).get("token")
                )
                if extracted and isinstance(extracted, str):
                    s = extracted.strip()
        except Exception:
            pass
    # Strip surrounding quotes
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        s = s[1:-1].strip()
    # Strip optional 'Authorization:' or 'Bearer ' prefixes (even if repeated)
    while True:
        lower = s.lower()
        if lower.startswith("authorization:"):
            s = s[len("authorization:"):].strip()
        elif lower.startswith("bearer "):
            s = s[len("bearer "):].strip()
        elif (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
            s = s[1:-1].strip()
        else:
            break
    return s


def _fetch_tradovate_accounts_for_env(env: str, clean_tok: str) -> list:
    base_url = "https://live.tradovateapi.com/v1" if env == "live" else "https://demo.tradovateapi.com/v1"
    req = urllib.request.Request(
        f"{base_url}/account/list",
        headers={"Authorization": f"Bearer {clean_tok}", "Accept": "application/json"},
        method="GET"
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def discover_tradovate_account(env: str, token: str) -> dict:
    """
    Query Tradovate /v1/account/list using a Bearer token to automatically discover
    the user's Account ID and Account Spec (e.g. Tradeify / Lucid / Topstep account).
    Automatically sanitizes the token and falls back between 'demo' and 'live' on HTTP 401.
    """
    clean_tok = sanitize_tradovate_token(token)
    if not clean_tok:
        raise ValueError("Tradovate access_token is required")

    primary_env = "live" if env == "live" else "demo"
    alt_env = "demo" if primary_env == "live" else "live"
    resolved_env = primary_env

    try:
        accounts = _fetch_tradovate_accounts_for_env(primary_env, clean_tok)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            try:
                accounts = _fetch_tradovate_accounts_for_env(alt_env, clean_tok)
                resolved_env = alt_env
            except Exception:
                raise ValueError(
                    f"HTTP Error {e.code}: Unauthorized (Token expired or invalid on both Demo & Live servers — please refresh trader.tradovate.com and copy the active token)"
                )
        else:
            raise

    if not isinstance(accounts, list) or len(accounts) == 0:
        # If primary returned 200 but empty list, also check alt_env just in case
        try:
            alt_accounts = _fetch_tradovate_accounts_for_env(alt_env, clean_tok)
            if isinstance(alt_accounts, list) and len(alt_accounts) > 0:
                accounts = alt_accounts
                resolved_env = alt_env
        except Exception:
            pass

    if not isinstance(accounts, list) or len(accounts) == 0:
        raise ValueError("No Tradovate accounts found for this token")

    active_accs = [a for a in accounts if isinstance(a, dict) and a.get("active", True)]
    chosen = active_accs[0] if active_accs else accounts[0]
    return {
        "account_id": int(chosen.get("id") or 0),
        "account_spec": str(chosen.get("name") or "").strip(),
        "resolved_env": resolved_env,
        "clean_token": clean_tok,
        "accounts": [
            {
                "id": int(a.get("id") or 0),
                "name": str(a.get("name") or "").strip(),
                "active": bool(a.get("active", True))
            }
            for a in accounts if isinstance(a, dict)
        ]
    }


def renew_tradovate_token(env: str, token: str) -> str:
    """
    Call Tradovate /v1/auth/renewaccesstoken to extend the life of an active Web/API Bearer token.
    Returns the renewed token string (or existing token if endpoint returns empty/unchanged).
    """
    clean_tok = sanitize_tradovate_token(token)
    if not clean_tok:
        return ""
    base_url = "https://live.tradovateapi.com/v1" if env == "live" else "https://demo.tradovateapi.com/v1"
    req = urllib.request.Request(
        f"{base_url}/auth/renewaccesstoken",
        headers={"Authorization": f"Bearer {clean_tok}", "Accept": "application/json"},
        method="GET"
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if isinstance(data, dict):
        new_tok = sanitize_tradovate_token(data.get("accessToken") or data.get("access_token") or "")
        if new_tok:
            return new_tok
    return clean_tok


def execute_target_http(order_payload: dict, target_cfg: dict, log_fn):
    """Send order payload to a specific Futures Prop Firm target via Webhook Bridge or Tradovate REST API."""
    target_name = target_cfg.get("name") or target_cfg.get("prop_firm") or "Futures"
    mode = target_cfg.get("mode", "webhook")
    try:
        if mode == "webhook":
            url = (target_cfg.get("webhook_url") or "").strip()
            if not url:
                log_fn("FUTURES", f"[{target_name}] Simulated {order_payload['event']}: {order_payload['action']} {order_payload['quantity']} {order_payload['symbol']} (No webhook_url configured)")
                return
            body = format_webhook_payload(order_payload, target_cfg)
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "MT5-Copier-Hub/3.3"},
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                log_fn("TO FUTURES", f"[{target_name}] Webhook {order_payload['event']} -> {order_payload['action']} {order_payload['quantity']} {order_payload['symbol']} (HTTP {resp.status})")
        else:
            tv = target_cfg.get("tradovate", {})
            env = tv.get("env", "demo")
            token = sanitize_tradovate_token(tv.get("access_token") or "")
            if not token:
                log_fn("FUTURES", f"[{target_name}] Simulated Tradovate {order_payload['event']}: {order_payload['action']} {order_payload['quantity']} {order_payload['symbol']} (No access_token configured)")
                return
            acc_spec = (tv.get("account_spec") or "").strip()
            acc_id = int(tv.get("account_id") or 0)
            if not acc_spec or acc_id <= 0:
                try:
                    disc = discover_tradovate_account(env, token)
                    acc_spec = acc_spec or disc["account_spec"]
                    acc_id = acc_id if acc_id > 0 else disc["account_id"]
                    env = disc.get("resolved_env") or env
                    tv["env"] = env
                    tv["account_spec"] = acc_spec
                    tv["account_id"] = acc_id
                    tv["access_token"] = token
                    log_fn("FUTURES", f"[{target_name}] Auto-discovered Tradovate account: {acc_spec} (ID: {acc_id}, env: {env})")
                except Exception as de:
                    log_fn("WARN", f"[{target_name}] Tradovate account auto-discovery warning: {de}")
            base_url = "https://live.tradovateapi.com/v1" if env == "live" else "https://demo.tradovateapi.com/v1"
            tv_body = {
                "accountSpec": acc_spec,
                "accountId": acc_id,
                "action": order_payload["action"],
                "symbol": order_payload["symbol"],
                "orderQty": int(order_payload["quantity"]),
                "orderType": "Market",
                "isAutomated": True
            }
            req = urllib.request.Request(
                f"{base_url}/order/placeorder",
                data=json.dumps(tv_body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept": "application/json"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                log_fn("TO FUTURES", f"[{target_name}] Tradovate {order_payload['event']} -> {order_payload['action']} {order_payload['quantity']} {order_payload['symbol']} (HTTP {resp.status})")
    except Exception as e:
        log_fn("ERROR", f"[{target_name}] Futures order failed ({order_payload['action']} {order_payload['quantity']} {order_payload['symbol']}): {e}")


def dispatch_futures_order(order_payload: dict, target_cfg: dict, log_fn):
    """Record order in history and fire non-blocking HTTP request in background thread."""
    base_record = {
        "event": order_payload["event"],
        "ticket": order_payload["ticket"],
        "src_symbol": order_payload["src_symbol"],
        "symbol": order_payload["symbol"],
        "action": order_payload["action"],
        "quantity": order_payload["quantity"]
    }
    enriched_record = {
        **base_record,
        "target_id": target_cfg.get("id", "lucid_main"),
        "target_name": target_cfg.get("name", "Lucid Trading"),
        "prop_firm": target_cfg.get("prop_firm", "Lucid Trading")
    }
    with lucid_lock:
        lucid_dispatched_orders.append(base_record)
        futures_dispatched_orders.append(enriched_record)
    t = threading.Thread(target=execute_target_http, args=(base_record, target_cfg, log_fn), daemon=True)
    t.start()


def apply_master_webhook_signal(req_data: dict, process_snapshot_fn, log_fn) -> tuple:
    """
    Process an incoming TradingView / Tradovate / Custom Master Webhook signal.
    Supports two payload formats:
      1. Full snapshot: {"positions": [{"ticket": 8001, "symbol": "MNQZ6", "type": 0, "volume": 2}]}
      2. Action event:  {"symbol": "MNQZ6", "action": "buy"|"sell"|"close"|"partial", "quantity": 2, "ticket": 8001}
    Returns (success: bool, response_dict: dict).
    """
    with external_master_lock:
        if isinstance(req_data.get("positions"), list):
            snapshot = []
            for p in req_data["positions"]:
                if not isinstance(p, dict) or not p.get("symbol"):
                    continue
                t_id = int(p.get("ticket") or abs(hash(p["symbol"])) % 900000 + 100000)
                snapshot.append({
                    "ticket": t_id,
                    "symbol": str(p["symbol"]).strip(),
                    "type": int(p.get("type", 0)),
                    "volume": float(p.get("volume", 1.0)),
                    "price": float(p.get("price", 0.0)),
                    "sl": float(p.get("sl", 0.0)),
                    "tp": float(p.get("tp", 0.0))
                })
            old_snapshot = dict(external_master_positions)
            new_positions, cmds = process_snapshot_fn(old_snapshot, snapshot)
            external_master_positions.clear()
            external_master_positions.update(new_positions)
            log_fn("MASTER WEBHOOK", f"Processed position snapshot ({len(snapshot)} open positions)")
            return True, {"success": True, "open_positions": len(external_master_positions), "commands_sent": cmds}

        symbol = str(req_data.get("symbol") or req_data.get("ticker") or "").strip()
        action = str(req_data.get("action") or req_data.get("side") or "").strip().lower()
        qty = float(req_data.get("quantity") or req_data.get("contracts") or req_data.get("volume") or 1.0)
        if not symbol or action not in ("buy", "long", "sell", "short", "close", "exit", "flat", "partial"):
            return False, {"error": "Webhook payload must provide 'symbol' and valid 'action' (buy/sell/close/partial) or 'positions' array"}

        explicit_ticket = req_data.get("ticket")
        old_snapshot = {int(k): dict(v) for k, v in external_master_positions.items()}

        if explicit_ticket is not None:
            ticket = int(explicit_ticket)
            cur_map = {int(k): dict(v) for k, v in old_snapshot.items()}

            if action in ("buy", "long", "sell", "short"):
                pos_type = 0 if action in ("buy", "long") else 1
                cur_map[ticket] = {
                    "ticket": ticket,
                    "symbol": symbol,
                    "type": pos_type,
                    "volume": qty,
                    "price": float(req_data.get("price", 0.0)),
                    "sl": float(req_data.get("sl", 0.0)),
                    "tp": float(req_data.get("tp", 0.0))
                }
            elif action == "partial":
                if ticket in cur_map:
                    rem = max(0.0, float(cur_map[ticket]["volume"]) - qty)
                    if rem <= 1e-6:
                        del cur_map[ticket]
                    else:
                        cur_map[ticket]["volume"] = rem
            elif action in ("close", "exit", "flat"):
                if ticket in cur_map:
                    del cur_map[ticket]
                else:
                    for k in [k for k, v in cur_map.items() if v.get("symbol") == symbol]:
                        del cur_map[k]
            snapshot_list = list(cur_map.values())
        else:
            # Ticketless TradingView / Webhook mode: use net-position layer reconciliation per symbol
            base_id = abs(hash(symbol)) % 80000 + 20000
            other_positions = [dict(v) for v in old_snapshot.values() if v.get("symbol") != symbol]
            sym_old_positions = {int(k): dict(v) for k, v in old_snapshot.items() if v.get("symbol") == symbol}

            cur_net = 0.0
            for v in sym_old_positions.values():
                v_vol = float(v.get("volume", 0.0))
                cur_net += v_vol if int(v.get("type", 0)) == 0 else -v_vol

            if req_data.get("net_pos") is not None or req_data.get("position_size") is not None:
                raw_np = req_data.get("net_pos") if req_data.get("net_pos") is not None else req_data.get("position_size")
                target_net = float(raw_np)
            elif action in ("buy", "long"):
                target_net = round(cur_net + qty, 6)
            elif action in ("sell", "short"):
                target_net = round(cur_net - qty, 6)
            elif action == "partial":
                if abs(cur_net) <= 1e-6:
                    target_net = 0.0
                else:
                    rem_mag = max(0.0, round(abs(cur_net) - qty, 6))
                    target_net = rem_mag if cur_net > 0 else -rem_mag
            else:  # close / exit / flat
                target_net = 0.0

            net_items = []
            if abs(target_net) > 1e-6:
                net_items.append({
                    "base_id": base_id,
                    "symbol": symbol,
                    "type": 0 if target_net > 0 else 1,
                    "volume": round(abs(target_net), 6),
                    "price": float(req_data.get("price", 0.0))
                })
            sym_layers = reconcile_net_position_layers(sym_old_positions, net_items)
            snapshot_list = other_positions + sym_layers
            ticket = sym_layers[-1]["ticket"] if sym_layers else (base_id * 100 + 1)

        new_positions, cmds = process_snapshot_fn(old_snapshot, snapshot_list)
        external_master_positions.clear()
        external_master_positions.update(new_positions)
        log_fn("MASTER WEBHOOK", f"Signal '{action.upper()} {qty} {symbol}' (ticket #{ticket}) -> {len(cmds)} MT5 cmd(s)")
        return True, {"success": True, "ticket": ticket, "open_positions": len(external_master_positions), "commands_sent": cmds}


_contract_name_cache = {}


def _resolve_tradovate_contract_name(base_url: str, token: str, contract_id: int) -> str:
    if contract_id in _contract_name_cache:
        return _contract_name_cache[contract_id]
    req = urllib.request.Request(
        f"{base_url}/contract/item?id={int(contract_id)}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET"
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        name = (data.get("name") or str(contract_id)).strip()
        _contract_name_cache[contract_id] = name
        return name


def reconcile_net_position_layers(old_positions: dict, net_items: list) -> list:
    """
    Convert Tradovate Net Positions (netPos per contract) into MT5-compatible ticket layers.
      - Initial open: creates Layer #1 ticket (e.g. base_id * 100 + 1 for Buy, +51 for Sell).
      - Scale-In (netPos increases): keeps existing layer tickets intact and appends a new layer ticket
        for the added contracts so FTMOReceiver.mq5 opens the additional volume without skipping!
      - Partial Close (netPos decreases): reduces/closes from the newest layer ticket(s) (LIFO).
      - Reverse / Flip (netPos changes sign): omits all opposite-side layer tickets (triggering CLOSE)
        and creates a new layer ticket for the new direction (triggering OPEN).
    """
    snapshot = []
    for item in net_items:
        sym = item["symbol"]
        pos_type = int(item["type"])
        target_vol = float(item["volume"])
        base_id = int(item.get("base_id") or (700000 + abs(hash(sym)) % 90000))
        src_acc_id = int(item.get("source_account_id") or 0)
        src_acc_spec = str(item.get("source_account_spec") or "").strip()

        existing_layers = sorted(
            [
                dict(p) for p in old_positions.values()
                if p.get("symbol") == sym and int(p.get("type", 0)) == pos_type
            ],
            key=lambda x: int(x["ticket"])
        )
        old_total = round(sum(float(p["volume"]) for p in existing_layers), 6)

        if abs(target_vol - old_total) <= 1e-6 and existing_layers:
            for layer in existing_layers:
                layer["source_account_id"] = src_acc_id
                layer["source_account_spec"] = src_acc_spec
                snapshot.append(layer)
        elif target_vol > old_total + 1e-6:
            for layer in existing_layers:
                layer["source_account_id"] = src_acc_id
                layer["source_account_spec"] = src_acc_spec
                snapshot.append(layer)
            added_vol = round(target_vol - old_total, 6)
            prefix = base_id * 100 + (51 if pos_type == 1 else 1)
            next_ticket = max([int(p["ticket"]) for p in existing_layers], default=prefix - 1) + 1
            snapshot.append({
                "ticket": next_ticket,
                "symbol": sym,
                "type": pos_type,
                "volume": added_vol,
                "price": float(item.get("price", 0.0)),
                "sl": 0.0,
                "tp": 0.0,
                "source_account_id": src_acc_id,
                "source_account_spec": src_acc_spec
            })
        else:
            # Partial close across existing layers (LIFO)
            to_reduce = round(old_total - target_vol, 6)
            kept_reversed = []
            for layer in reversed(existing_layers):
                l_vol = float(layer["volume"])
                if to_reduce >= l_vol - 1e-6:
                    to_reduce = round(max(0.0, to_reduce - l_vol), 6)
                    # Layer fully closed -> omit from snapshot so process_position_snapshot sends CLOSE
                elif to_reduce > 1e-6:
                    layer["volume"] = round(l_vol - to_reduce, 6)
                    layer["source_account_id"] = src_acc_id
                    layer["source_account_spec"] = src_acc_spec
                    to_reduce = 0.0
                    kept_reversed.append(layer)
                else:
                    layer["source_account_id"] = src_acc_id
                    layer["source_account_spec"] = src_acc_spec
                    kept_reversed.append(layer)
            snapshot.extend(reversed(kept_reversed))

    return snapshot


def _reconcile_and_dispatch_raw_positions(
    positions_raw: list,
    base_url: str,
    token: str,
    target_acc_id: int,
    target_acc_spec: str,
    process_snapshot_fn
) -> list:
    """Convert raw Tradovate position dicts into net_items, reconcile layers, and invoke process_snapshot_fn."""
    net_items = []
    for p in positions_raw:
        if not isinstance(p, dict):
            continue
        p_acc_id = int(p.get("accountId") or 0)
        if target_acc_id and p_acc_id != target_acc_id:
            continue
        net_pos = int(p.get("netPos") or 0)
        if net_pos == 0:
            continue
        contract_id = int(p.get("contractId") or 0)
        sym = (p.get("symbol") or "").strip()
        if not sym and contract_id:
            sym = _resolve_tradovate_contract_name(base_url, token, contract_id)
        if not sym:
            continue
        base_id = int(p.get("id") or (700000 + contract_id))
        net_items.append({
            "base_id": base_id,
            "symbol": sym,
            "type": 0 if net_pos > 0 else 1,
            "volume": float(abs(net_pos)),
            "price": float(p.get("netPrice") or 0.0),
            "source_account_id": p_acc_id or target_acc_id,
            "source_account_spec": target_acc_spec
        })

    with external_master_lock:
        old_snapshot = dict(external_master_positions)
        snapshot = reconcile_net_position_layers(old_snapshot, net_items)
        if old_snapshot != {item["ticket"]: item for item in snapshot}:
            new_positions, cmds = process_snapshot_fn(old_snapshot, snapshot)
            external_master_positions.clear()
            external_master_positions.update(new_positions)
            return cmds
    return []


def process_tradovate_ws_frame(raw_frame: str, futures_cfg: dict, process_snapshot_fn, log_fn) -> list:
    """
    Process a single Tradovate WebSocket text frame ('o', 'h', or 'a[...]'):
      - On 'user/syncrequest' initial payload (d.positions & d.contracts), caches contract names and syncs positions.
      - On real-time 'props' push (d.entityType == 'position'), updates tradovate_ws_positions in < 5ms
        and immediately dispatches OPEN / PARTIAL / CLOSE to FTMO!
    Returns list of MT5 commands sent (if any).
    """
    if not raw_frame:
        return []
    text = raw_frame.strip()
    if text in ("o", "h", "[]"):
        return []
    if text.startswith("a["):
        text = text[1:]
    if not text.startswith("["):
        return []

    try:
        items = json.loads(text)
    except Exception:
        return []
    if not isinstance(items, list):
        return []

    ms = (futures_cfg or {}).get("master_source", {})
    tv_m = ms.get("tradovate_master", {})
    env = tv_m.get("env", "demo")
    base_url = "https://live.tradovateapi.com/v1" if env == "live" else "https://demo.tradovateapi.com/v1"
    token = sanitize_tradovate_token(tv_m.get("access_token") or "")
    target_acc_id = int(tv_m.get("account_id") or 0)
    target_acc_spec = str(tv_m.get("account_spec") or "").strip()

    all_cmds = []
    position_changed = False

    for msg in items:
        if not isinstance(msg, dict):
            continue
        d = msg.get("d")
        if not isinstance(d, dict):
            continue

        # 1. Initial user/syncrequest snapshot containing contracts & positions arrays
        if isinstance(d.get("contracts"), list):
            for c in d["contracts"]:
                if isinstance(c, dict) and c.get("id") and c.get("name"):
                    _contract_name_cache[int(c["id"])] = str(c["name"]).strip()

        if isinstance(d.get("positions"), list):
            with external_master_lock:
                tradovate_ws_positions.clear()
                for p in d["positions"]:
                    if not isinstance(p, dict):
                        continue
                    p_acc_id = int(p.get("accountId") or 0)
                    if target_acc_id and p_acc_id != target_acc_id:
                        continue
                    pos_id = int(p.get("id") or (700000 + int(p.get("contractId") or 0)))
                    if int(p.get("netPos") or 0) != 0:
                        tradovate_ws_positions[pos_id] = dict(p)
            position_changed = True

        # 2. Real-time 'props' push event
        if msg.get("e") == "props":
            entity_type = str(d.get("entityType") or "").strip()
            event_type = str(d.get("eventType") or d.get("event") or "").strip()
            entity = d.get("entity")
            if entity_type == "contract" and isinstance(entity, dict) and entity.get("id") and entity.get("name"):
                _contract_name_cache[int(entity["id"])] = str(entity["name"]).strip()
            elif entity_type == "position" and isinstance(entity, dict):
                p_acc_id = int(entity.get("accountId") or 0)
                if not target_acc_id or p_acc_id == target_acc_id:
                    pos_id = int(entity.get("id") or (700000 + int(entity.get("contractId") or 0)))
                    net_pos = int(entity.get("netPos") or 0)
                    with external_master_lock:
                        if event_type == "Deleted" or net_pos == 0:
                            tradovate_ws_positions.pop(pos_id, None)
                        else:
                            tradovate_ws_positions[pos_id] = dict(entity)
                    position_changed = True

    if position_changed:
        tradovate_ws_status["last_event_at"] = time.time()
        with external_master_lock:
            pos_list = list(tradovate_ws_positions.values())
        cmds = _reconcile_and_dispatch_raw_positions(
            pos_list, base_url, token, target_acc_id, target_acc_spec, process_snapshot_fn
        )
        all_cmds.extend(cmds)

    return all_cmds


class _TradovateStdlibWebSocket:
    """Zero-dependency RFC 6455 TLS WebSocket client for wss://(demo|live).tradovateapi.com/v1/websocket."""

    def __init__(self, env: str, timeout: float = 8.0):
        self.host = "live.tradovateapi.com" if env == "live" else "demo.tradovateapi.com"
        self.path = "/v1/websocket"
        self.timeout = timeout
        self.sock = None

    def connect(self):
        raw_sock = socket.create_connection((self.host, 443), timeout=self.timeout)
        ctx = ssl.create_default_context()
        self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Origin: https://trader.tradovate.com\r\n"
            f"User-Agent: MT5-Copier-Hub/3.3\r\n\r\n"
        )
        self.sock.sendall(handshake.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise ConnectionError("Tradovate WebSocket handshake closed prematurely")
            resp += chunk
        header_line = resp.split(b"\r\n", 1)[0].decode("ascii", errors="ignore")
        if "101" not in header_line:
            raise ConnectionError(f"Tradovate WebSocket upgrade rejected: {header_line}")
        self.sock.settimeout(1.0)

    def send_text(self, text: str):
        payload = text.encode("utf-8")
        mask_key = os.urandom(4)
        header = bytearray([0x81])  # FIN + text frame
        length = len(payload)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytearray(payload[i] ^ mask_key[i % 4] for i in range(length))
        self.sock.sendall(header + masked)

    def _recv_exact(self, n: int) -> bytes:
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("Tradovate WebSocket EOF")
            buf += chunk
        return buf

    def recv_frame(self) -> str:
        try:
            b1, b2 = self._recv_exact(2)
        except socket.timeout:
            return ""
        opcode = b1 & 0x0F
        masked = (b2 & 0x80) != 0
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        mask_key = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length) if length > 0 else b""
        if masked:
            payload = bytes(payload[i] ^ mask_key[i % 4] for i in range(length))
        if opcode == 0x8:  # Close frame
            raise ConnectionError("Tradovate WebSocket closed by server")
        if opcode == 0x9:  # Ping -> send masked Pong
            pong_mask = os.urandom(4)
            pong_hdr = bytearray([0x8A, 0x80 | len(payload)]) + pong_mask
            pong_body = bytearray(payload[i] ^ pong_mask[i % 4] for i in range(len(payload)))
            self.sock.sendall(pong_hdr + pong_body)
            return ""
        if opcode == 0x1:  # Text frame
            return payload.decode("utf-8", errors="ignore")
        return ""

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None


def start_tradovate_master_poller(load_cfg_fn, process_snapshot_fn, log_fn):
    """
    v3.2 Pure Real-Time Tradovate Master WebSocket Engine:
      - Connects to Tradovate WebSocket (wss://.../v1/websocket -> authorize -> user/syncrequest)
        for <100ms event-driven position push with ZERO REST polling rate-limit usage.
    """
    def _loop():
        while True:
            try:
                cfg = load_cfg_fn()
                tv_m = (cfg or {}).get("master_source", {}).get("tradovate_master", {})
                token = sanitize_tradovate_token(tv_m.get("access_token") or "")
                if not tv_m.get("enabled") or not token:
                    tradovate_ws_status["connected"] = False
                    time.sleep(1.5)
                    continue

                env = tv_m.get("env", "demo")
                acc_id = int(tv_m.get("account_id") or 0)
                ws = _TradovateStdlibWebSocket(env)
                try:
                    ws.connect()
                    tradovate_ws_status["connected"] = True
                    tradovate_ws_status["env"] = env
                    log_fn("FUTURES", f"Tradovate Master WebSocket connected ({env.upper()} real-time stream active)")
                    last_hb = time.time()
                    authed = False
                    synced = False

                    while True:
                        cur_cfg = load_cfg_fn()
                        cur_tv_m = (cur_cfg or {}).get("master_source", {}).get("tradovate_master", {})
                        cur_tok = sanitize_tradovate_token(cur_tv_m.get("access_token") or "")
                        if not cur_tv_m.get("enabled") or cur_tok != token or cur_tv_m.get("env", "demo") != env:
                            break

                        frame = ws.recv_frame()
                        if frame == "o" and not authed:
                            ws.send_text(f"authorize\n1\n\n{token}")
                            authed = True
                        elif frame:
                            if not synced and ('"i":1' in frame or '"i": 1' in frame) and ('"s":200' in frame or '"s": 200' in frame):
                                sync_body = json.dumps({"accounts": [acc_id]}) if acc_id > 0 else "{}"
                                ws.send_text(f"user/syncrequest\n2\n\n{sync_body}")
                                synced = True
                            process_tradovate_ws_frame(frame, cur_cfg, process_snapshot_fn, log_fn)

                        now = time.time()
                        if now - last_hb >= 2.5:
                            ws.send_text("[]")
                            last_hb = now
                except Exception as ws_err:
                    tradovate_ws_status["connected"] = False
                    log_fn("WARN", f"Tradovate WebSocket stream interrupted ({ws_err}); reconnecting in 2s...")
                finally:
                    tradovate_ws_status["connected"] = False
                    ws.close()

                time.sleep(2.0)
            except Exception as e:
                log_fn("WARN", f"Tradovate Master WebSocket loop warning: {e}")
                time.sleep(2.0)

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return t


def renew_all_tradovate_tokens_once(futures_cfg: dict, save_cfg_fn, log_fn) -> dict:
    """
    Renew all active Tradovate Bearer tokens (both Master poller and Target accounts)
    via /v1/auth/renewaccesstoken so web session tokens do not expire after 80 minutes.
    Also auto-populates missing account_spec / account_id via /v1/account/list.
    """
    cfg = normalize_futures_config(futures_cfg)
    changed = False
    renewed_count = 0

    # 1. Renew Tradovate Master token if configured
    tv_m = cfg.get("master_source", {}).get("tradovate_master", {})
    m_tok = (tv_m.get("access_token") or "").strip()
    if m_tok:
        m_env = tv_m.get("env", "demo")
        try:
            new_tok = renew_tradovate_token(m_env, m_tok)
            if new_tok and new_tok != m_tok:
                tv_m["access_token"] = new_tok
                m_tok = new_tok
                changed = True
            renewed_count += 1
            record_tradovate_token_status(MASTER_TOKEN_KEY, m_tok, "active")
            if not tv_m.get("account_spec") or int(tv_m.get("account_id") or 0) <= 0:
                disc = discover_tradovate_account(m_env, m_tok)
                tv_m["account_spec"] = tv_m.get("account_spec") or disc["account_spec"]
                tv_m["account_id"] = int(tv_m.get("account_id") or 0) or disc["account_id"]
                changed = True
        except Exception as e:
            record_tradovate_token_status(MASTER_TOKEN_KEY, m_tok, "expired" if _is_auth_error(e) else "error", str(e))
            log_fn("WARN", f"Tradovate Master token renewal warning: {e}")

    # 2. Renew Tradovate Target tokens (each independent login is renewed and tracked separately)
    for t in cfg.get("targets", []):
        tv = t.get("tradovate", {})
        t_tok = (tv.get("access_token") or "").strip()
        if not t_tok:
            continue
        t_env = tv.get("env", "demo")
        t_key = t.get("id", "")
        try:
            new_tok = renew_tradovate_token(t_env, t_tok)
            if new_tok and new_tok != t_tok:
                tv["access_token"] = new_tok
                t_tok = new_tok
                changed = True
            renewed_count += 1
            record_tradovate_token_status(t_key, t_tok, "active")
            if not tv.get("account_spec") or int(tv.get("account_id") or 0) <= 0:
                disc = discover_tradovate_account(t_env, t_tok)
                tv["account_spec"] = tv.get("account_spec") or disc["account_spec"]
                tv["account_id"] = int(tv.get("account_id") or 0) or disc["account_id"]
                changed = True
        except Exception as e:
            record_tradovate_token_status(t_key, t_tok, "expired" if _is_auth_error(e) else "error", str(e))
            log_fn("WARN", f"[{t.get('name', 'Target')}] Tradovate token renewal warning: {e}")

    if changed and save_cfg_fn:
        if cfg.get("targets"):
            cfg["tradovate"] = dict(cfg["targets"][0].get("tradovate", {}))
        save_cfg_fn(cfg)
        log_fn("FUTURES", f"Auto-renewed/synced Tradovate session token(s) ({renewed_count} active)")

    return {"changed": changed, "renewed_count": renewed_count, "config": cfg}


def match_tradovate_accounts_to_config(futures_cfg: dict, discovered_accounts: list) -> dict:
    """
    Match Tradovate accounts returned by /v1/account/list (for one login/token) against
    configured targets and master, by numeric account_id first, then by account_spec name.
    Returns {"target_ids": [...], "master": bool}.
    Used so that syncing a Tradeify token only updates the Tradeify target, and an Apex token
    only updates the Apex target.
    """
    ids = set()
    names = set()
    for a in discovered_accounts or []:
        if not isinstance(a, dict):
            continue
        try:
            a_id = int(a.get("id") or 0)
        except (TypeError, ValueError):
            a_id = 0
        if a_id > 0:
            ids.add(a_id)
        a_name = str(a.get("name") or "").strip().lower()
        if a_name:
            names.add(a_name)

    def _matches(tv: dict) -> bool:
        if not isinstance(tv, dict):
            return False
        try:
            cfg_id = int(tv.get("account_id") or 0)
        except (TypeError, ValueError):
            cfg_id = 0
        if cfg_id > 0 and cfg_id in ids:
            return True
        cfg_spec = str(tv.get("account_spec") or "").strip().lower()
        return bool(cfg_spec) and cfg_spec in names

    target_ids = [
        t.get("id") for t in (futures_cfg or {}).get("targets", [])
        if isinstance(t, dict) and t.get("id") and _matches(t.get("tradovate", {}))
    ]
    tv_m = (futures_cfg or {}).get("master_source", {}).get("tradovate_master", {})
    return {"target_ids": target_ids, "master": _matches(tv_m)}


def start_tradovate_token_renewer(load_cfg_fn, save_cfg_fn, log_fn, interval_sec: int = 2100):
    """Background daemon that renews Tradovate Bearer tokens every 35 minutes (2100s).
    Runs one early pass shortly after startup so expired tokens (e.g. after a weekend/restart)
    are flagged on the dashboard right away instead of 35 minutes later."""
    def _loop():
        first = True
        while True:
            time.sleep(15 if first else max(60, interval_sec))
            first = False
            try:
                cfg = load_cfg_fn()
                res = renew_all_tradovate_tokens_once(cfg, save_cfg_fn, log_fn)
                # Keep the listed-contract cache warm so orders never wait on a front-month lookup
                refresh_whitelist_front_months(res.get("config") or cfg, log_fn)
            except Exception as e:
                log_fn("WARN", f"Tradovate token auto-renewer warning: {e}")

    t = threading.Thread(target=_loop, daemon=True)
    t.start()
    return t


