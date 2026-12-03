"""JSON (de)serialization of the engine state. Decimals are stored as strings."""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, fields
from datetime import date
from decimal import Decimal
from pathlib import Path

from .account import Account, Config, Phase, _Plan
from .stage import Fill, Slot, Stage, StageStatus


def _d(s) -> date:
    return date.fromisoformat(s)


def _enc(o):
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    if hasattr(o, "value"):
        return o.value
    raise TypeError(type(o))


def stage_to_dict(s: Stage) -> dict:
    return {
        "number": s.number, "lot": s.lot, "interval": s.interval, "sell_days": s.sell_days,
        "status": s.status, "fills": [asdict(f) for f in s.fills], "slots": [asdict(x) for x in s.slots],
    }


def stage_from_dict(d: dict) -> Stage:
    return Stage(
        number=d["number"], lot=d["lot"], interval=Decimal(d["interval"]),
        sell_days=[_d(x) for x in d["sell_days"]], status=StageStatus(d["status"]),
        fills=[Fill(_d(f["day"]), f["qty"], Decimal(f["price"]), f["kind"], f.get("slot")) for f in d["fills"]],
        slots=[Slot(x["index"], Decimal(x["price"]), x["qty"], x["filled"]) for x in d["slots"]],
    )


def account_to_dict(a: Account) -> dict:
    return {
        "name": a.name, "holdings": a.holdings,
        "config": {f.name: getattr(a.config, f.name) for f in fields(Config)},
        "phase": a.phase, "stages": [stage_to_dict(s) for s in a.stages],
        "pending_starts": [[d, l] for d, l in a.pending_starts], "waiting_lots": a.waiting_lots,
        "plans": [asdict(p) for p in a.plans], "recycled": a.recycled,
        "ladder_from": {str(k): v for k, v in a.ladder_from.items()}, "log": a.log,
    }


def account_from_dict(d: dict) -> Account:
    cfg = Config()
    for k, v in d.get("config", {}).items():
        cur = getattr(cfg, k, None)
        setattr(cfg, k, Decimal(v) if isinstance(cur, Decimal) else v)
    return Account(
        name=d["name"], holdings=d["holdings"], config=cfg, phase=Phase(d["phase"]),
        stages=[stage_from_dict(s) for s in d["stages"]],
        pending_starts=[(_d(x), l) for x, l in d["pending_starts"]], waiting_lots=list(d["waiting_lots"]),
        plans=[_Plan(p["stage"], [_d(x) for x in p["days"]], p["purpose"], Decimal(p["amount"])) for p in d["plans"]],
        recycled=set(d["recycled"]), ladder_from={int(k): _d(v) for k, v in d["ladder_from"].items()},
        log=list(d["log"]),
    )


def dumps(obj) -> str:
    return json.dumps(obj, default=_enc, ensure_ascii=False, indent=1)


def save_json(path: Path, obj) -> None:
    """Atomic write (temp file + rename) so a crash never leaves half a state file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(dumps(obj))
    os.replace(tmp, path)


def load_json(path: Path, default=None):
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))
