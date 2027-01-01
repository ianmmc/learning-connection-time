"""Advisory OpenRouter token prices (#1382), independent of spend estimates."""
import logging
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation, localcontext

from sqlalchemy import text

from infrastructure.acquisition.common.model_catalog import base_id

log = logging.getLogger(__name__)


@contextmanager
def _monitor(session):
    # A connection savepoint avoids flushing the caller's pending ORM work.
    con = session.connection()
    with con.begin_nested():
        previous = con.scalar(text("SHOW lock_timeout"))
        con.execute(text("SET LOCAL lock_timeout = '250ms'"))
        yield con if con.scalar(text("SELECT to_regclass('catalog_price_observation')")) else None
        # Rollback restores the setting on failure; RELEASE alone does not.
        con.execute(text("SELECT set_config('lock_timeout', :previous, true)"), {"previous": previous})


def council_prices(catalog, councils):
    ids = {base_id(m) for c in councils.values() if c
           for m in [*(c.get("voters") or []), c.get("judge")] if m}
    entries = {r["id"]: r for r in ((catalog or {}).get("rows") or ())
               if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] in ids}
    return entries, ids


def _changes(con, entries, model_ids):
    for model in sorted(set(model_ids)):
        try:
            pricing = entries[model]["pricing"]
            current = tuple(Decimal(str(pricing[k])) for k in ("prompt", "completion"))
        except (KeyError, TypeError, InvalidOperation):
            continue  # Missing prices aren't free tokens.
        if not all(p.is_finite() and p >= 0 for p in current):
            continue
        old = con.execute(text("""
            SELECT prompt_price, completion_price FROM catalog_price_observation
            WHERE model_id = :model ORDER BY observed_at DESC, id DESC LIMIT 1
        """), {"model": model}).first()
        if old != current:
            yield model, old, current


def _increased(before, after):
    # PostgreSQL numeric can exceed Decimal's default precision, even at exactly 5%.
    with localcontext(prec=len(before.as_tuple().digits) + 3):
        return after > before * Decimal("1.05")


def price_flags(session, catalog_entries, model_ids):
    """Read only; a first observation has no comparison point."""
    try:
        with _monitor(session) as con:
            if con is None:
                return []
            return [f"{model} {kind} price increased >5%: {before} -> {after} USD/token"
                    for model, old, current in _changes(con, catalog_entries, model_ids) if old
                    for kind, before, after in zip(("prompt", "completion"), old, current)
                    if _increased(before, after)]
    except Exception:
        log.exception("Catalog price check skipped")
        return []


def record_prices(session, catalog_entries, model_ids, observed_at):
    """Append changes inside the run transaction, without flushing pending ORM work."""
    try:
        with _monitor(session) as con:
            if con is None:
                log.warning("Catalog price recording skipped: catalog_price_observation missing")
                return
            for model, _, (prompt, completion) in _changes(con, catalog_entries, model_ids):
                con.execute(text("""
                    INSERT INTO catalog_price_observation
                        (model_id, prompt_price, completion_price, observed_at, source)
                    VALUES (:model, :prompt, :completion, :at, 'openrouter')
                """), dict(model=model, prompt=prompt, completion=completion, at=observed_at))
    except Exception:
        log.exception("Catalog price recording skipped")


def warn(session, receipt, entries, model_ids):
    if flags := price_flags(session, entries, model_ids):
        receipt["price_flags"] = flags
        try:
            for flag in flags:
                print(f"[warn] {flag}")
        except Exception:
            log.exception("Could not print catalog price flags")
