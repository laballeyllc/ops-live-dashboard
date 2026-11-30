"""
KPI Summary sync: pulls ShipStation, Finale, and Google Sheets data into
the kpi_* tables in Supabase, so site/kpi.html can total any date range
instantly through kpi_summary().

Why a sync and not live calls from the page: Finale's reports are too
large to generate inside a Netlify function's time limit (the Orders
report alone is 150k+ rows), and long ranges ("Last year", "All time")
would mean thousands of paged ShipStation calls per click.

Each section runs independently. A failure in one is logged to
kpi_sync_log and printed, and the others still run.

Usage:
    python pull_kpi_data.py                         # last 3 days through today (Central)
    python pull_kpi_data.py --nightly               # also refresh product attributes
    python pull_kpi_data.py --start 2025-01-01 --end 2026-10-05   # backfill ShipStation + sales
    python pull_kpi_data.py --only shipstation,sheets              # run selected sections

Sections: shipstation, queue, attrs, sales, builds, pos, receipts, sheets

Environment (GitHub Actions secrets / variables):
    SHIPSTATION_API_KEY, SHIPSTATION_API_SECRET
    FINALE_API_KEY, FINALE_API_SECRET
    SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY
    GOOGLE_SERVICE_ACCOUNT_JSON          (whole JSON key file contents)
    FINALE_BUILDS_REPORT_URL             (Finale report JSON URL, optional)
    FINALE_PO_REPORT_URL                 (optional)
    FINALE_RECEIPTS_REPORT_URL           (optional)
"""
import os
import re
import sys
import json
import hashlib
import argparse
import traceback
from datetime import datetime, date, timedelta, timezone

import requests
from dotenv import load_dotenv

from shipstation_client import ShipStationClient
# Only long-standing basics are borrowed from ops_common. Anything KPI-
# specific (business hours, daily sales) lives in this file, so changes
# to Ops Live can't break the KPI sync.
from ops_common import (
    CHICAGO_TZ,
    WAREHOUSE_LOCATION_NAME, FREIGHT_LOCATION_NAME,
    ORDERS_REPORT_URL, MASTER_PRODUCT_LIST_REPORT_URL,
    parse_shipstation_naive,
    fetch_finale_report,
    get_supabase_client,
)

load_dotenv()

BATCH = 500
END_OF_SHIFT_HOUR = 16  # 4 PM Central: assumed ship time when no label timestamp exists

WEEKLY_OPS_SHEET_ID = "15rlaJJB6Ag3syCU9Ro0dwbEzf1vGKRcS-qBanvPYvIc"   # "Data" tab: cycle counts
NEW_PRODUCT_SHEET_ID = "1UBikYa3_1Xg1v6qIDjZci4C_BESksB0saEt4d8pThoE"  # "Product Staging" tab

# First cycle-count location column on the Data tab. Every column from
# here to the end of the header row is treated as a location.
FIRST_LOCATION_HEADER = "ROW 1"


# ---------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------
# ---------------------------------------------------------------------
# Finance's on-time shipping KPI (Shipping OKR sheet, "Run Filtered SLA
# Analysis" Apps Script). Ported line for line and checked against the
# sheet's own results: Jun 1-Sep 30 2026 gives 13,066 lines analyzed,
# 12,090 passed (92.53%), with zero row-level differences.
#
#   - business hours: Mon-Fri, 8 AM-5 PM Central, no holidays
#   - clock: order date -> ship DATE at midnight (ShipStation ship dates
#     have no time, so a ship day counts from its 8 AM start)
#   - pass: <= 24 business hours
#   - counted per order LINE, not per order (the export has a row per item)
#   - eligible: status Shipped; ship-from "Dripping Springs Warehouse" or
#     "Austin Office & Warehouse"; line extended price >= 0; Custom Field 2
#     blank (excludes 'frt' freight and custom shipping options)
# ---------------------------------------------------------------------
FIN_SLA_HOURS = 24
FIN_WORK_START = 8
FIN_WORK_END = 17
FIN_WAREHOUSE_NAMES = ("Dripping Springs Warehouse", "Austin Office & Warehouse")
# "Austin Office & Warehouse" was deleted from ShipStation after the move,
# so /warehouses no longer lists it; orders from that era still carry its
# ID. 251393 is the deleted location the 2025-26 labels came from.
AUSTIN_WAREHOUSE_ID_FALLBACK = 251393


def _fin_normalize(d: datetime) -> datetime:
    while True:
        wd = d.weekday()
        if wd == 6:
            return (d + timedelta(days=1)).replace(hour=FIN_WORK_START, minute=0, second=0, microsecond=0)
        if wd == 5:
            return (d + timedelta(days=2)).replace(hour=FIN_WORK_START, minute=0, second=0, microsecond=0)
        if d.hour >= FIN_WORK_END:
            d = (d + timedelta(days=1)).replace(hour=FIN_WORK_START, minute=0, second=0, microsecond=0)
            continue
        if d.hour < FIN_WORK_START:
            d = d.replace(hour=FIN_WORK_START, minute=0, second=0, microsecond=0)
        return d


def finance_business_hours(order_local: datetime, ship_day: date) -> float:
    """order_local: naive Central time. ship_day: the ship date."""
    start = order_local
    end = datetime(ship_day.year, ship_day.month, ship_day.day)
    if start >= end:
        return 0.0
    start, end = _fin_normalize(start), _fin_normalize(end)
    if start >= end:
        return 0.0
    sd = start.replace(hour=0, minute=0, second=0, microsecond=0)
    ed = end.replace(hour=0, minute=0, second=0, microsecond=0)
    if sd == ed:
        return (end.hour - start.hour) + (end.minute - start.minute) / 60
    first = (FIN_WORK_END - start.hour) - start.minute / 60
    last = (end.hour - FIN_WORK_START) + end.minute / 60
    n, it = 0, sd + timedelta(days=1)
    while it < ed:
        if it.weekday() < 5:
            n += 1
        it += timedelta(days=1)
    return n * (FIN_WORK_END - FIN_WORK_START) + first + last


def finance_lines(o: dict, sla_wh_ids: set) -> int:
    """How many of this order's lines Finance's KPI counts (0 if the order
    itself doesn't qualify)."""
    adv = o.get("advancedOptions") or {}
    if o.get("orderStatus") != "shipped" or adv.get("warehouseId") not in sla_wh_ids:
        return 0
    if str(adv.get("customField2") or "").strip():
        return 0
    n = 0
    for it in o.get("items") or []:
        try:
            ext = float(it.get("unitPrice")) * float(it.get("quantity") or 0)
        except (TypeError, ValueError):
            continue
        if ext >= 0:
            n += 1
    return n


def finance_hours_for(order_dt_utc: datetime | None, ship_day: date | None):
    if not order_dt_utc or not ship_day:
        return None
    local = order_dt_utc.astimezone(CHICAGO_TZ).replace(tzinfo=None)
    return round(finance_business_hours(local, ship_day), 2)



def business_hours_elapsed(start: datetime, end: datetime) -> float:
    """Hours between start and end with weekends excluded (Saturday 00:00
    through Monday 00:00, Chicago time): the 48-hour clock pauses over the
    weekend. Same rule Ops Live used for its SLA clock."""
    if not start or not end or end <= start:
        return 0.0
    total_seconds = (end - start).total_seconds()
    excluded_seconds = 0.0
    cursor = start.astimezone(CHICAGO_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    while cursor.astimezone(timezone.utc) < end:
        day_end = cursor + timedelta(days=1)
        if cursor.weekday() in (5, 6):
            overlap_start = max(cursor.astimezone(timezone.utc), start)
            overlap_end = min(day_end.astimezone(timezone.utc), end)
            if overlap_end > overlap_start:
                excluded_seconds += (overlap_end - overlap_start).total_seconds()
        cursor = day_end
    return (total_seconds - excluded_seconds) / 3600.0


def central_today() -> date:
    return datetime.now(CHICAGO_TZ).date()


def daterange(start: date, end: date):
    d = start
    while d <= end:
        yield d
        d += timedelta(days=1)


def upsert(client, table: str, rows: list[dict], on_conflict: str) -> None:
    for i in range(0, len(rows), BATCH):
        client.table(table).upsert(rows[i:i + BATCH], on_conflict=on_conflict).execute()
    print(f"  upserted {len(rows)} rows into {table}")


def log(client, section: str, ok: bool, detail: str) -> None:
    try:
        client.table("kpi_sync_log").insert({"section": section, "ok": ok, "detail": detail[:2000]}).execute()
    except Exception as e:  # logging must never take the run down
        print(f"  (could not write kpi_sync_log: {e})")


DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%B %d, %Y", "%d %b %Y")


def parse_any_date(value):
    """Dates arrive in several shapes across Finale and Sheets. Returns a
    date or None; never guesses on something it can't parse."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        if value > 10_000_000_000:          # epoch milliseconds
            return datetime.fromtimestamp(value / 1000, tz=timezone.utc).date()
        if 20000 < value < 80000:           # Sheets serial date
            return date(1899, 12, 30) + timedelta(days=int(value))
        return None
    s = str(value).strip()
    if not s or s == "--":
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", s):
        s = s[:10]
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def to_number(value):
    if isinstance(value, (int, float)):
        return float(value)
    if value is None:
        return None
    s = str(value).strip().replace(",", "").replace("$", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def pick(row: dict, candidates: list[str]):
    """First non-empty value among candidate column names (exact match,
    then case/whitespace-insensitive)."""
    for c in candidates:
        v = row.get(c)
        if v not in (None, "", "--"):
            return v
    norm = {re.sub(r"\s+", " ", k).strip().lower(): v for k, v in row.items() if isinstance(k, str)}
    for c in candidates:
        v = norm.get(c.lower())
        if v not in (None, "", "--"):
            return v
    return None


# ---------------------------------------------------------------------
# ShipStation
# ---------------------------------------------------------------------

def ss_paged(client: ShipStationClient, path: str, params: dict, key: str) -> list[dict]:
    out, page = [], 1
    while True:
        data = client._get(path, {**params, "page": page, "pageSize": 500})
        out.extend(data.get(key) or [])
        if page >= (data.get("pages") or 1):
            return out
        page += 1


WAREHOUSE_TAG = "austin warehouse"
FREIGHT_TAG = "atx freight"


def is_frt(o: dict) -> bool:
    return str((o.get("advancedOptions") or {}).get("customField2") or "").strip().lower() == "frt"


LEGACY_CUTOFF = "2026-06-01"   # Dripping Springs ship-from locations in use from June 2026


def queue_name(order_or_shipment: dict, warehouse_id, freight_id, tag_names: dict | None = None,
               legacy_ids: set | None = None) -> str:
    """Warehouse / Freight / '' (not ours). Same rule as Ops Live for every
    order since the Dripping Springs locations went live:

      1. Ship From = Dripping Springs Warehouse / Freight -> that queue.
         This is the ONLY rule for orders from June 2026 on, so the KPI
         page and Ops Live classify current orders identically.
      2. Older orders, where Ship From can't tell (the deleted "Austin
         Office & Warehouse" location, or Unassigned/blank before June
         2026): Custom Field 2 = 'frt' -> Freight (tested ~97% against
         the Freight location in June 2026), else the tags ('ATX Freight'
         -> Freight, 'Austin Warehouse' -> Warehouse). An Austin-location
         order with neither counts as Warehouse, since it shipped from us.
      3. Anything else (vendor/dropship locations such as PA or United
         Scientific, or Unassigned after June 2026) -> ''.
    Pass tag_names=None to classify by Ship From alone (labels)."""
    adv = order_or_shipment.get("advancedOptions") or {}
    wh = adv.get("warehouseId", order_or_shipment.get("warehouseId"))
    if wh == warehouse_id:
        return "Warehouse"
    if wh == freight_id:
        return "Freight"
    legacy_ids = legacy_ids or {}
    austin = wh in legacy_ids.get("austin", set())
    unassigned_ids = legacy_ids.get("unassigned", set())
    order_day = str(order_or_shipment.get("orderDate") or "")[:10]
    old_unassigned = (wh is None or wh in unassigned_ids) and order_day and order_day < LEGACY_CUTOFF
    if not (austin or old_unassigned):
        return ""
    if is_frt(order_or_shipment):
        return "Freight"
    if tag_names is not None:
        tags = {str(tag_names.get(t, "")).strip().lower() for t in (order_or_shipment.get("tagIds") or [])}
        if FREIGHT_TAG in tags:
            return "Freight"
        if WAREHOUSE_TAG in tags:
            return "Warehouse"
    return "Warehouse" if austin else ""


def tag_only_queue(o: dict, tag_names: dict) -> str | None:
    """What the tags alone say (stored for testing the 'frt' flag)."""
    tags = {str(tag_names.get(t, "")).strip().lower() for t in (o.get("tagIds") or [])}
    if FREIGHT_TAG in tags:
        return "Freight"
    if WAREHOUSE_TAG in tags:
        return "Warehouse"
    return None


def items_of(order: dict) -> list[dict]:
    items = []
    for it in order.get("items") or []:
        sku = (it.get("sku") or "").strip()
        qty = int(it.get("quantity") or 0)
        if sku and qty:
            items.append({"sku": sku, "qty": qty})
    return items


def end_of_shift_instant(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, END_OF_SHIFT_HOUR, tzinfo=CHICAGO_TZ).astimezone(timezone.utc)


def order_row(o: dict, wh_id, fr_id, tag_names: dict, sla_wh_ids: set, legacy_ids: dict | None = None) -> dict:
    """Saves what ShipStation has on the order itself. Label-based ship
    dates and times are filled in afterwards by reconcile_ship_times()."""
    oid = o["orderId"]
    order_dt = parse_shipstation_naive(o.get("orderDate"))
    ship_date = parse_any_date((o.get("shipDate") or "")[:10]) if o.get("orderStatus") == "shipped" else None
    ship_dt, source = None, None
    if ship_date:
        ship_dt, source = end_of_shift_instant(ship_date), "end_of_shift"
    items = items_of(o)
    bh = finance_hours_for(order_dt, ship_date)
    return {
        "order_id": oid,
        "order_number": o.get("orderNumber"),
        "queue": queue_name(o, wh_id, fr_id, tag_names, legacy_ids),
        "status": o.get("orderStatus"),
        "order_dt": order_dt.isoformat() if order_dt else None,
        "order_date": order_dt.astimezone(CHICAGO_TZ).date().isoformat() if order_dt else None,
        "ship_date": ship_date.isoformat() if ship_date else None,
        "ship_dt": ship_dt.isoformat() if ship_dt else None,
        "ship_dt_source": source,
        # Time in queue uses Finance's clock (Mon-Fri 8-5, order to ship
        # day): ShipStation has no reliable ship timestamps.
        "queue_bhours": bh,
        "ship_date_source": "order" if ship_date else None,
        "cf2_frt": is_frt(o),
        "tag_queue": tag_only_queue(o, tag_names),
        "units": sum(i["qty"] for i in items),
        "items": items,
        "ship_from_id": (o.get("advancedOptions") or {}).get("warehouseId"),
        "fin_lines": finance_lines(o, sla_wh_ids),
        "fin_bhours": bh,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def sync_shipstation_window(ss, sb, start: date, end: date, wh_id, fr_id, tag_names: dict, sla_wh_ids: set,
                            legacy_ids: dict | None = None) -> None:
    s_str, e_str = f"{start} 00:00:00", f"{end} 23:59:59"
    print(f"ShipStation {start} to {end}")

    placed = ss_paged(ss, "/orders", {"orderDateStart": s_str, "orderDateEnd": e_str}, "orders")
    print(f"  {len(placed)} orders placed")
    # Orders shipped in the window but placed before it. ShipStation has no
    # shipDate filter, so this uses a modifyDate net around the window --
    # reliable for recent dates (hourly runs); finds nothing for old dates.
    shipped = ss_paged(ss, "/orders", {
        "orderStatus": "shipped",
        "modifyDateStart": f"{start - timedelta(days=3)} 00:00:00",
        "modifyDateEnd": f"{end + timedelta(days=3)} 23:59:59",
    }, "orders")
    shipped = [o for o in shipped if start.isoformat() <= (o.get("shipDate") or "")[:10] <= end.isoformat()]
    print(f"  {len(shipped)} older orders shipped (found by modify date)")
    shipments = ss_paged(ss, "/shipments", {
        "shipDateStart": start.isoformat(), "shipDateEnd": end.isoformat(),
        "includeShipmentItems": "false",
    }, "shipments")
    print(f"  {len(shipments)} shipment records")

    shipment_rows = []
    for sh in shipments:
        created = parse_shipstation_naive(sh.get("createDate"))
        shipment_rows.append({
            "shipment_id": sh.get("shipmentId"),
            "order_id": sh.get("orderId"),
            "order_number": str(sh.get("orderNumber") or "").strip() or None,
            "queue": queue_name(sh, wh_id, fr_id),
            "ship_date": (sh.get("shipDate") or "")[:10] or None,
            "create_dt": created.isoformat() if created else None,
            "voided": bool(sh.get("voided")),
        })

    window_orders: dict[int, dict] = {}
    for o in placed + shipped:          # shipped second: its status wins on overlap
        window_orders[o["orderId"]] = o
    rows = [order_row(o, wh_id, fr_id, tag_names, sla_wh_ids, legacy_ids) for o in window_orders.values()]
    upsert(sb, "kpi_orders", rows, "order_id")
    upsert(sb, "kpi_shipments", [r for r in shipment_rows if r["shipment_id"]], "shipment_id")


def fetch_all(sb, table: str, columns: str, apply_filters) -> list[dict]:
    out, page = [], 0
    while True:
        q = apply_filters(sb.table(table).select(columns)).order(columns.split(",")[0]).range(page * 1000, page * 1000 + 999)
        data = q.execute().data or []
        out.extend(data)
        if len(data) < 1000:
            return out
        page += 1


def reconcile_ship_times(sb, start: date, end: date) -> str:
    """Fills in ship dates ShipStation no longer has on the order, then
    recomputes business hours. Ship date, in order of preference:
      1. the order's own shipDate                         (source 'order')
      2. Finance's ShipStation export from before the May 2026 update,
         loaded once into kpi_ship_date_overrides         (source 'export')
      3. the earliest label for the order                 (source 'label')
    Labels and the export are matched by order ID, else by ORDER NUMBER:
    orders were re-imported on 2026-03-25 with new IDs, but order numbers
    carried over. Also gives each label its order's Warehouse/Freight
    queue, since pre-2026 labels came from a ship-from that no longer exists."""
    since = (start - timedelta(days=45)).isoformat()
    labels = fetch_all(sb, "kpi_shipments", "shipment_id,order_number,ship_date,create_dt,voided,queue",
                       lambda q: q.gte("ship_date", since).eq("voided", False))
    first_label: dict[str, dict] = {}
    for l in labels:
        num = l.get("order_number")
        if not num or not l.get("ship_date"):
            continue
        key = (l.get("create_dt") or l["ship_date"])
        if num not in first_label or key < (first_label[num].get("create_dt") or first_label[num]["ship_date"]):
            first_label[num] = l

    overrides = fetch_all(sb, "kpi_ship_date_overrides", "order_id,order_number,ship_date", lambda q: q)
    ov_by_id = {o["order_id"]: o["ship_date"] for o in overrides if o.get("ship_date")}
    num_counts: dict[str, int] = {}
    for o in overrides:
        num_counts[str(o.get("order_number") or "")] = num_counts.get(str(o.get("order_number") or ""), 0) + 1
    ov_by_num = {str(o["order_number"]): o["ship_date"] for o in overrides
                 if o.get("ship_date") and num_counts.get(str(o.get("order_number") or "")) == 1}

    orders = fetch_all(sb, "kpi_orders",
                       "order_id,order_number,status,order_dt,ship_date,ship_date_source,fin_bhours,queue",
                       lambda q: q.gte("order_date", since).lte("order_date", end.isoformat()))
    queue_by_number = {}
    updates, by_source = [], {"export": 0, "label": 0}
    for o in orders:
        num = str(o.get("order_number") or "").strip()
        if num and o.get("queue"):
            queue_by_number[num] = o["queue"]
        if o.get("status") != "shipped":
            continue
        lab = first_label.get(num)
        if o.get("ship_date_source") == "order" and o.get("ship_date"):
            ship_date, src = o["ship_date"], "order"
        else:
            ov = ov_by_id.get(o["order_id"]) or ov_by_num.get(num)
            if ov:
                ship_date, src = ov, "export"
            elif lab:
                ship_date, src = lab["ship_date"], "label"
            else:
                continue
        order_dt = datetime.fromisoformat(o["order_dt"]) if o.get("order_dt") else None
        bh = finance_hours_for(order_dt, parse_any_date(ship_date))
        if (src == o.get("ship_date_source") and ship_date == o.get("ship_date")
                and o.get("fin_bhours") is not None and bh is not None
                and abs(float(o["fin_bhours"]) - bh) < 0.005):
            continue
        if lab and lab.get("create_dt"):
            ship_dt, dt_src = datetime.fromisoformat(lab["create_dt"]), "label"
        else:
            ship_dt, dt_src = end_of_shift_instant(parse_any_date(ship_date)), "end_of_shift"
        if src in by_source:
            by_source[src] += 1
        updates.append({
            "order_id": o["order_id"],
            "ship_date": ship_date,
            "ship_date_source": src,
            "ship_dt": ship_dt.isoformat(),
            "ship_dt_source": dt_src,
            "queue_bhours": bh,
            "fin_bhours": bh,
        })
    if updates:
        upsert(sb, "kpi_orders", updates, "order_id")

    label_queue = [{"shipment_id": l["shipment_id"], "queue": queue_by_number[l["order_number"]]}
                   for l in labels
                   if not l.get("queue") and l.get("order_number") in queue_by_number]
    if label_queue:
        upsert(sb, "kpi_shipments", label_queue, "shipment_id")
    return (f"ship dates filled from Finance export on {by_source['export']} orders, from labels on "
            f"{by_source['label']}; {len(updates)} orders updated; queue set on {len(label_queue)} labels")


def finance_warehouse_ids(ss, warehouse_id) -> set:
    ids = {warehouse_id}
    try:
        for w in ss._get("/warehouses") or []:
            if (w.get("warehouseName") or "").strip() in FIN_WAREHOUSE_NAMES:
                ids.add(w["warehouseId"])
    except Exception as e:
        print(f"  could not list warehouses: {e}")
    if not any(i != warehouse_id for i in ids):
        ids.add(AUSTIN_WAREHOUSE_ID_FALLBACK)
    return ids


def legacy_location_ids(ss, warehouse_id, sla_wh_ids: set) -> dict:
    """IDs of the deleted Austin location and of 'Unassigned'."""
    unassigned = set()
    try:
        for w in ss._get("/warehouses") or []:
            if (w.get("warehouseName") or "").strip().lower() == "unassigned":
                unassigned.add(w["warehouseId"])
    except Exception as e:
        print(f"  could not list warehouses: {e}")
    return {"austin": {i for i in sla_wh_ids if i != warehouse_id}, "unassigned": unassigned}


def section_shipstation(sb, start: date, end: date) -> str:
    ss = ShipStationClient()
    wh_id = ss.get_warehouse_id(WAREHOUSE_LOCATION_NAME)
    fr_id = ss.get_warehouse_id(FREIGHT_LOCATION_NAME)
    tag_names = ss.list_tags()
    sla_wh_ids = finance_warehouse_ids(ss, wh_id)
    legacy_ids = legacy_location_ids(ss, wh_id, sla_wh_ids)
    print(f"  on-time KPI ship-from IDs: {sorted(sla_wh_ids)}; legacy: {dict((k, sorted(v)) for k, v in legacy_ids.items())}")
    chunk_start = start
    while chunk_start <= end:      # weekly chunks keep each request set small on backfills
        chunk_end = min(chunk_start + timedelta(days=6), end)
        sync_shipstation_window(ss, sb, chunk_start, chunk_end, wh_id, fr_id, tag_names, sla_wh_ids, legacy_ids)
        chunk_start = chunk_end + timedelta(days=1)
    detail = reconcile_ship_times(sb, start, end)
    print(f"  {detail}")
    return f"{start} to {end}: {detail}"


def section_queue(sb) -> str:
    """Today's Warehouse/Freight queue, units per product. Overwrites
    today's row on each run, so each day keeps its last snapshot."""
    ss = ShipStationClient()
    wh_id = ss.get_warehouse_id(WAREHOUSE_LOCATION_NAME)
    fr_id = ss.get_warehouse_id(FREIGHT_LOCATION_NAME)
    tag_names = ss.list_tags()
    queued = ss_paged(ss, "/orders", {"orderStatus": "awaiting_shipment"}, "orders")
    units: dict[str, float] = {}
    for o in queued:
        if queue_name(o, wh_id, fr_id, tag_names, {"austin": set(), "unassigned": set()}) not in ("Warehouse", "Freight"):
            continue
        for it in items_of(o):
            units[it["sku"]] = units.get(it["sku"], 0) + it["qty"]
    today = central_today().isoformat()
    sb.table("kpi_queue_daily").delete().eq("snap_date", today).execute()
    rows = [{"snap_date": today, "product_id": k, "units": v} for k, v in units.items()]
    if rows:
        upsert(sb, "kpi_queue_daily", rows, "snap_date,product_id")
    return f"{len(rows)} products, {sum(units.values()):.0f} units in queue"


# ---------------------------------------------------------------------
# Finale
# ---------------------------------------------------------------------

def _cell_text(row: dict, *names) -> str | None:
    """First non-empty text among the named columns of a report row, or None. Headers are compared
    flattened and lower-cased (they can carry line breaks); Finale writes "--" for an empty cell."""
    flat = lambda n: " ".join(str(n).split()).lower()
    wanted = {flat(n) for n in names}
    for key, value in row.items():
        if flat(key) in wanted and value not in (None, "", "--"):
            text = str(value).strip()
            if text:
                return text
    return None


def fetch_master_attrs() -> dict[str, dict]:
    """{product_id: {category, downpack}} for EVERY product in Finale's flat "Master product list" report,
    not only the ones on a recent order. The build script never drafts a build for a SKU whose Downpack
    Product is No, and the dashboard needs that for products that are not on any recent order (AAU-55GAL
    blocked an order for a week with no settings on file). Downpack Product is only returned if the report's
    column set includes it (the report URL pins the columns), so the columns and the number of products with
    a value are printed: the log shows at a glance whether the column is there."""
    rows = fetch_finale_report(MASTER_PRODUCT_LIST_REPORT_URL)
    out: dict[str, dict] = {}
    for row in rows:
        pid = (row.get("Product ID") or "").strip() if isinstance(row.get("Product ID"), str) else ""
        if not pid:
            continue
        out[pid] = {"category": _cell_text(row, "Category"), "downpack": _cell_text(row, "Downpack Product")}
    columns = sorted({str(k) for r in rows[:100] for k in r.keys()})
    print(f"  master product list: {len(out)} products; columns: {columns}")
    print(f"  {sum(1 for v in out.values() if v['downpack'])} of {len(out)} products have a Downpack Product value, "
          f"{sum(1 for v in out.values() if v['category'])} have a Category")
    return out


def section_attrs(sb) -> str:
    """Product attributes from the same Finale Orders report Ops Live uses
    (Category, CHEM, LAB ROOM, Downpack Product, HAZMAT), plus Category and
    Downpack Product for every other product from the Master product list."""
    rows = fetch_finale_report(ORDERS_REPORT_URL)
    attrs: dict[str, dict] = {}
    for r in rows:
        pid = (r.get("Product ID") or "").strip()
        if not pid or pid == "Multiple products":
            continue
        entry = attrs.setdefault(pid, {"product_id": pid})
        for col, key in (("Category", "category"), ("CHEM", "chem"), ("LAB ROOM", "lab_room"),
                         ("Downpack Product", "downpack"), ("HAZMAT", "hazmat")):
            v = r.get(col)
            if v not in (None, "", "--"):
                entry[key] = str(v).strip()
    # The master list is the product record itself, so where it has a value it wins. Non-fatal: if the report
    # can't be read, the order-based attributes above are still saved as before.
    master: dict[str, dict] = {}
    try:
        master = fetch_master_attrs()
    except Exception as e:
        print(f"  master product list unavailable (non-fatal): {e}")
    for pid, m in master.items():
        if pid in attrs:
            for key in ("category", "downpack"):
                if m.get(key):
                    attrs[pid][key] = m[key]
    now = datetime.now(timezone.utc).isoformat()
    out = [{"category": None, "chem": None, "lab_room": None, "downpack": None, "hazmat": None,
            **a, "updated_at": now} for a in attrs.values()]
    upsert(sb, "kpi_product_attrs", out, "product_id")
    # Products in the master list but on no recent order: only category/downpack are known, and only the ones
    # with a value are written (rows grouped by which columns they carry), so nothing already saved for them
    # (chem, lab room, hazmat, an earlier downpack) is overwritten with a blank.
    extra: list[dict] = []
    for pid, m in master.items():
        if pid in attrs:
            continue
        row = {"product_id": pid, "updated_at": now}
        for key in ("category", "downpack"):
            if m.get(key):
                row[key] = m[key]
        if len(row) > 2:
            extra.append(row)
    groups: dict[tuple, list[dict]] = {}
    for row in extra:
        groups.setdefault(tuple(sorted(row)), []).append(row)
    for group in groups.values():
        upsert(sb, "kpi_product_attrs", group, "product_id")
    return f"{len(out)} products from orders, {len(extra)} more from the master list"


def norm_key(k) -> str:
    return re.sub(r"\s+", " ", str(k)).strip().lower()


def resolve_columns(rows: list[dict], spec: dict) -> dict:
    """Finds each needed column by keywords instead of exact names, since
    Finale report headers vary ('Qty to produce', 'Product to produce'...).
    spec: field -> list of alternatives; each alternative is a tuple of
    words that must all appear in the header (first alternative wins);
    a word starting with '!' must NOT appear.
    Returns field -> actual column name (or None)."""
    columns = []
    for r in rows[:200]:
        for k in r.keys():
            if k not in columns:
                columns.append(k)
    out = {}
    for field, alternatives in spec.items():
        out[field] = None
        for words in alternatives:
            hit = next((c for c in columns
                        if all((w[1:] not in norm_key(c)) if w.startswith("!") else (w in norm_key(c)) for w in words)),
                       None)
            if hit:
                out[field] = hit
                break
    return out


def describe(mapping: dict, rows: list[dict]) -> str:
    cols = []
    for r in rows[:200]:
        for k in r.keys():
            if k not in cols:
                cols.append(k)
    found = ", ".join(f"{f}='{c}'" for f, c in mapping.items())
    return f"columns used: {found} | all columns: {[norm_key(c) for c in cols]}"


def fill_down(rows: list[dict], keys: list) -> list[dict]:
    """Finale pivot reports put a group value (order ID, supplier...) on
    the first row of a group and leave it blank on the rows below. Carry
    the last seen value down so every row is self-contained."""
    keys = [k for k in keys if k]
    carried: dict = {}
    out = []
    for r in rows:
        r = dict(r)
        for k in keys:
            if r.get(k) not in (None, "", "--"):
                carried[k] = r[k]
            elif k in carried:
                r[k] = carried[k]
        out.append(r)
    return out


def load_report(env_name: str):
    url = os.environ.get(env_name, "").strip()
    if not url:
        return None
    url = url.replace("/pivotTableStream/", "/pivotTable/")   # the Stream form returns a web page, not data
    return fetch_finale_report(url)


def is_total_row(r: dict) -> bool:
    return any(str(v).strip().upper().startswith("TOTAL") for v in r.values() if isinstance(v, str))


def require(mapping: dict, fields: list, rows: list, what: str) -> None:
    missing = [f for f in fields if not mapping.get(f)]
    if missing:
        raise RuntimeError(f"{what}: couldn't find column(s) for {missing}. {describe(mapping, rows)}")


def section_builds(sb) -> str:
    rows = load_report("FINALE_BUILDS_REPORT_URL")
    if rows is None:
        return "skipped: FINALE_BUILDS_REPORT_URL not set"
    m = resolve_columns(rows, {
        "build_id": [("build", "id"), ("build",)],
        "product": [("product", "produce"), ("product", "id"), ("product",)],
        "qty": [("qty", "produce"), ("quantity", "produce"), ("qty",), ("quantity",)],
        "done": [("complete", "actual"), ("complete",), ("completed",)],
    })
    require(m, ["build_id", "qty", "done"], rows, "Builds report")
    rows = fill_down(rows, [m["build_id"]])
    out = {}
    for r in rows:
        if is_total_row(r):
            continue
        bid, done, qty = r.get(m["build_id"]), parse_any_date(r.get(m["done"])), to_number(r.get(m["qty"]))
        if not bid or not done or not qty:
            continue
        key = str(bid).strip()
        if key not in out:
            out[key] = {"build_id": key, "product_id": str(r.get(m["product"]) or "").strip() if m["product"] else "",
                        "quantity": qty, "complete_date": done.isoformat()}
    if not out:
        raise RuntimeError(f"Builds report: {len(rows)} rows, none usable. {describe(m, rows)}")
    upsert(sb, "kpi_builds", list(out.values()), "build_id")
    return f"{len(out)} builds; {describe(m, rows)}"


PO_EXCLUDED_STATUSES = ("draft", "cancel", "created")


def section_pos(sb) -> str:
    rows = load_report("FINALE_PO_REPORT_URL")
    if rows is None:
        return "skipped: FINALE_PO_REPORT_URL not set"
    m = resolve_columns(rows, {
        "po_id": [("order", "id"), ("po", "!date", "!status"), ("order", "!date", "!status", "!ship", "!receiv")],
        "supplier": [("supplier",), ("vendor",)],
        "date": [("order", "date", "!receiv", "!ship"), ("date", "!receiv", "!eta")],
        "status": [("order", "status"), ("status",)],
        "subtotal": [("subtotal",), ("total",)],
        "item": [("product", "id"), ("item",), ("product",)],
    })
    require(m, ["po_id", "date", "subtotal"], rows, "PO report")
    rows = fill_down(rows, [m["po_id"], m["supplier"], m["date"], m["status"]])
    pos: dict = {}
    for r in rows:
        if is_total_row(r):
            continue
        po = r.get(m["po_id"])
        d = parse_any_date(r.get(m["date"]))
        if not po or not d:
            continue
        status = str(r.get(m["status"]) or "").lower() if m["status"] else ""
        key = str(po).strip()
        e = pos.setdefault(key, {"po_id": key, "supplier": str(r.get(m["supplier"]) or "").strip() if m["supplier"] else "",
                                 "order_date": d.isoformat(), "status": status, "line_sum": 0.0, "has_lines": False,
                                 "header_value": 0.0})
        val = to_number(r.get(m["subtotal"])) or 0.0
        if m["item"] and r.get(m["item"]) not in (None, "", "--"):
            e["line_sum"] += val
            e["has_lines"] = True
        else:
            e["header_value"] = max(e["header_value"], val)   # a group row carrying the PO's total
    out, skipped_ids = [], []
    for e in pos.values():
        if any(x in e["status"] for x in PO_EXCLUDED_STATUSES):
            skipped_ids.append(e["po_id"])
            continue
        out.append({"po_id": e["po_id"], "supplier": e["supplier"], "order_date": e["order_date"],
                    "value": e["line_sum"] if e["has_lines"] else e["header_value"]})
    if not out:
        raise RuntimeError(f"PO report: {len(rows)} rows, none usable. {describe(m, rows)}")
    upsert(sb, "kpi_purchase_orders", out, "po_id")
    # A PO saved by an earlier run may since have been cancelled: remove it.
    for i in range(0, len(skipped_ids), 200):
        sb.table("kpi_purchase_orders").delete().in_("po_id", skipped_ids[i:i + 200]).execute()
    skipped = len(skipped_ids)
    statuses = sorted({e["status"] for e in pos.values()})
    return f"{len(out)} POs ({skipped} draft/cancelled skipped; statuses seen {statuses}); {describe(m, rows)}"


def section_receipts(sb) -> str:
    rows = load_report("FINALE_RECEIPTS_REPORT_URL")
    if rows is None:
        return "skipped: FINALE_RECEIPTS_REPORT_URL not set"
    m = resolve_columns(rows, {
        "product": [("product", "id"), ("product",)],
        "supplier": [("supplier",), ("vendor",), ("origin",)],
        "ordered": [("order", "date", "!receiv", "!ship"), ("po", "date", "!receiv")],
        "received": [("receiv", "date"), ("receiv",), ("deliver",), ("shipment", "date")],
        "ref": [("shipment", "id"), ("receipt",), ("order", "id")],
    })
    require(m, ["ordered", "received"], rows, "Receipts report")
    rows = fill_down(rows, [m["product"], m["supplier"]])
    out: dict = {}
    for r in rows:
        if is_total_row(r):
            continue
        ordered, received = parse_any_date(r.get(m["ordered"])), parse_any_date(r.get(m["received"]))
        if not ordered or not received or received < ordered:
            continue
        pid = str(r.get(m["product"]) or "").strip() if m["product"] else ""
        supplier = str(r.get(m["supplier"]) or "").strip() if m["supplier"] else ""
        ref = str(r.get(m["ref"]) or "") if m["ref"] else ""
        key = hashlib.md5(f"{ref}|{pid}|{supplier}|{ordered}|{received}".encode()).hexdigest()
        out[key] = {"receipt_key": key, "product_id": pid, "supplier": supplier,
                    "order_date": ordered.isoformat(), "receive_date": received.isoformat(),
                    "lead_days": (received - ordered).days}
    if not out:
        raise RuntimeError(f"Receipts report: {len(rows)} rows, none usable. {describe(m, rows)}")
    upsert(sb, "kpi_receipts", list(out.values()), "receipt_key")
    note = "" if m["supplier"] else " WARNING: no supplier column, so lead time can't split domestic/import."
    return f"{len(out)} receipts;{note} {describe(m, rows)}"


# ---------------------------------------------------------------------
# Google Sheets
# ---------------------------------------------------------------------

def sheets_token() -> str:
    from google.oauth2 import service_account
    from google.auth.transport.requests import Request
    raw = os.environ.get("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if not raw:
        raise RuntimeError("GOOGLE_SERVICE_ACCOUNT_JSON is not set.")
    creds = service_account.Credentials.from_service_account_info(
        json.loads(raw), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
    creds.refresh(Request())
    return creds.token


def sheet_values(token: str, sheet_id: str, rng: str) -> list[list]:
    resp = requests.get(
        f"https://sheets.googleapis.com/v4/spreadsheets/{sheet_id}/values/{requests.utils.quote(rng)}",
        params={"valueRenderOption": "UNFORMATTED_VALUE", "dateTimeRenderOption": "FORMATTED_STRING"},
        headers={"Authorization": f"Bearer {token}"}, timeout=60)
    if resp.status_code == 403:
        raise RuntimeError(f"No access to sheet {sheet_id}. Share it (Viewer) with the service account.")
    resp.raise_for_status()
    return resp.json().get("values", [])


def parse_accuracy(value):
    if isinstance(value, str) and value.strip().endswith("%"):
        n = to_number(value.strip()[:-1])
        return n / 100 if n is not None else None
    n = to_number(value)
    if n is None:
        return None
    return n / 100 if n > 1.5 else n


def parse_cycle_counts(values: list[list]) -> list[dict]:
    if not values:
        return []
    header = [str(h).strip() for h in values[0]]
    if FIRST_LOCATION_HEADER not in header:
        raise RuntimeError(f"Data tab header has no '{FIRST_LOCATION_HEADER}' column.")
    first = header.index(FIRST_LOCATION_HEADER)
    locations = [(i, header[i]) for i in range(first, len(header)) if header[i]]
    out = []
    for row in values[1:]:
        week = parse_any_date(row[0]) if row else None
        if not week:
            continue
        for i, loc in locations:
            if i < len(row):
                acc = parse_accuracy(row[i])
                if acc is not None:
                    out.append({"count_week": week.isoformat(), "location": loc, "accuracy": acc})
    return out


WEEK_OF = re.compile(r"^\s*week of\s+(\d{1,2}/\d{1,2}/\d{2,4})", re.IGNORECASE)


def parse_product_staging(values: list[list]) -> list[dict]:
    """'Week of M/D/YYYY' starts a block; each following row with a product
    name plus a grade or SKU is one product. Undated blocks are skipped."""
    out, week = [], None
    for idx, row in enumerate(values):
        cells = [str(c).strip() if c is not None else "" for c in row] + [""] * 4
        m = WEEK_OF.match(cells[0])
        if m:
            week = parse_any_date(m.group(1))
            continue
        if not week or cells[0].lower() in ("product", ""):
            continue
        product, grade, la_sku = cells[0], cells[1], cells[3]
        if not (grade or la_sku):
            continue
        key = hashlib.md5(f"{idx}|{week}|{product}|{grade}|{la_sku}".encode()).hexdigest()
        out.append({"row_key": key, "week_of": week.isoformat(), "product": product,
                    "grade": grade, "la_sku": la_sku})
    return out


def section_sheets(sb) -> str:
    token = sheets_token()
    counts = parse_cycle_counts(sheet_values(token, WEEKLY_OPS_SHEET_ID, "Data!A1:AZ3000"))
    if counts:
        upsert(sb, "kpi_cycle_counts", counts, "count_week,location")
    staged = parse_product_staging(sheet_values(token, NEW_PRODUCT_SHEET_ID, "Product Staging!A1:K2000"))
    sb.table("kpi_products_added").delete().neq("row_key", "").execute()
    if staged:
        upsert(sb, "kpi_products_added", staged, "row_key")
    return f"{len(counts)} cycle-count cells, {len(staged)} staged products"


# ---------------------------------------------------------------------
# Diagnostics: counts and IDs only, no customer details.
# ---------------------------------------------------------------------

def _top(counter: dict, n: int = 15) -> str:
    items = sorted(counter.items(), key=lambda kv: -kv[1])[:n]
    return "; ".join(f"{k}: {v}" for k, v in items) or "(none)"


def diagnose_window(ss, start: date, end: date, wh_names: dict, tag_names: dict, store_names: dict) -> None:
    print(f"\n######## {start} to {end} ########")
    placed = ss_paged(ss, "/orders", {"orderDateStart": f"{start} 00:00:00", "orderDateEnd": f"{end} 23:59:59"}, "orders")
    shipments = ss_paged(ss, "/shipments", {"shipDateStart": start.isoformat(), "shipDateEnd": end.isoformat(),
                                            "includeShipmentItems": "false"}, "shipments")
    print(f"orders placed: {len(placed)}   shipment records: {len(shipments)}")

    def count(fn, rows):
        c = {}
        for r in rows:
            k = fn(r)
            for kk in (k if isinstance(k, list) else [k]):
                c[kk] = c.get(kk, 0) + 1
        return c

    adv = lambda o: o.get("advancedOptions") or {}
    print("by status:        ", _top(count(lambda o: o.get("orderStatus"), placed)))
    print("by ship-from:     ", _top(count(lambda o: f"{adv(o).get('warehouseId')} ({wh_names.get(adv(o).get('warehouseId'), '?')})", placed)))
    print("by store:         ", _top(count(lambda o: store_names.get(adv(o).get("storeId"), adv(o).get("storeId")), placed)))
    print("by tag:           ", _top(count(lambda o: [tag_names.get(t, t) for t in (o.get("tagIds") or [])] or ["(no tags)"], placed), 20))
    shipped = [o for o in placed if o.get("orderStatus") == "shipped"]
    print(f"shipped orders with shipDate: {sum(1 for o in shipped if o.get('shipDate'))} of {len(shipped)}")
    print(f"externallyFulfilled: {sum(1 for o in placed if o.get('externallyFulfilled'))}   "
          f"mergedOrSplit: {sum(1 for o in placed if adv(o).get('mergedOrSplit'))}   "
          f"has parentId: {sum(1 for o in placed if adv(o).get('parentId'))}   "
          f"active=false: {sum(1 for o in placed if o.get('active') is False)}")
    print(f"order numbers containing '-': {sum(1 for o in placed if '-' in str(o.get('orderNumber') or ''))}")
    print("shipments by ship-from:", _top(count(lambda s: f"{s.get('warehouseId')} ({wh_names.get(s.get('warehouseId'), '?')})", shipments)))

    placed_ids = {o["orderId"] for o in placed}
    unmatched = [s for s in shipments if s.get("orderId") not in placed_ids and not s.get("voided")]
    print(f"shipments whose order was placed in this window: {len(shipments) - len(unmatched)}; not: {len(unmatched)}")
    for s in unmatched[:6]:
        print(f"  label {s.get('shipmentId')}: orderId {s.get('orderId')} orderNumber {s.get('orderNumber')} "
              f"shipDate {s.get('shipDate')} ship-from {s.get('warehouseId')}")
        try:
            o = ss._get(f"/orders/{s.get('orderId')}")
            a = o.get("advancedOptions") or {}
            print(f"    -> order {o.get('orderNumber')}: orderDate {o.get('orderDate')} createDate {o.get('createDate')} "
                  f"status {o.get('orderStatus')} shipDate {o.get('shipDate')} ship-from {a.get('warehouseId')} "
                  f"store {store_names.get(a.get('storeId'), a.get('storeId'))} "
                  f"tags {[tag_names.get(t, t) for t in (o.get('tagIds') or [])]} "
                  f"mergedOrSplit {a.get('mergedOrSplit')} parentId {a.get('parentId')} "
                  f"mergedIds {len(a.get('mergedIds') or [])} active {o.get('active')}")
        except Exception as e:
            print(f"    -> could not fetch: {e}")
    no_date = [o for o in shipped if not o.get("shipDate")][:4]
    for o in no_date:
        a = adv(o)
        print(f"  shipped without shipDate: order {o.get('orderNumber')} orderDate {o.get('orderDate')} "
              f"modifyDate {o.get('modifyDate')} externallyFulfilled {o.get('externallyFulfilled')} "
              f"mergedOrSplit {a.get('mergedOrSplit')} parentId {a.get('parentId')} "
              f"tags {[tag_names.get(t, t) for t in (o.get('tagIds') or [])]}")


def run_diagnose(start: date | None, end: date | None) -> int:
    ss = ShipStationClient()
    wh_names = {w["warehouseId"]: w.get("warehouseName") for w in ss._get("/warehouses")}
    print("ShipStation ship-from locations:", "; ".join(f"{k} = {v}" for k, v in wh_names.items()))
    tag_names = ss.list_tags()
    store_names = ss.list_stores()
    windows = [(start, end)] if start and end else [
        (date(2025, 3, 5), date(2025, 3, 11)),
        (date(2026, 2, 9), date(2026, 2, 15)),
        (date(2026, 9, 21), date(2026, 9, 27)),
    ]
    for s, e in windows:
        diagnose_window(ss, s, e, wh_names, tag_names, store_names)
    return 0


# ---------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--nightly", action="store_true", help="also refresh product attributes and Finale reports")
    ap.add_argument("--only", help="comma-separated sections to run")
    ap.add_argument("--diagnose", action="store_true", help="print ShipStation structure counts and exit")
    args = ap.parse_args()
    if args.diagnose:
        return run_diagnose(parse_any_date(args.start) if args.start else None,
                            parse_any_date(args.end) if args.end else None)

    today = central_today()
    end = parse_any_date(args.end) if args.end else today
    start = parse_any_date(args.start) if args.start else end - timedelta(days=3)

    # Daily sales and COGS are written by Ops Live's turnover job
    # (product_sales_daily), the single source for turnover in both tools.
    sections = ["shipstation", "queue", "sheets"]
    if args.nightly or args.start:
        sections = ["attrs", "shipstation", "queue", "builds", "pos", "receipts", "sheets"]
    if args.only:
        sections = [s.strip() for s in args.only.split(",") if s.strip()]

    sb = get_supabase_client()
    if "attrs" not in sections:
        has_attrs = sb.table("kpi_product_attrs").select("product_id").limit(1).execute().data
        if not has_attrs:
            sections.insert(0, "attrs")   # first run: product attributes are required for the mix

    runners = {
        "shipstation": lambda: section_shipstation(sb, start, end),
        "queue": lambda: section_queue(sb),
        "attrs": lambda: section_attrs(sb),
        "builds": lambda: section_builds(sb),
        "pos": lambda: section_pos(sb),
        "receipts": lambda: section_receipts(sb),
        "sheets": lambda: section_sheets(sb),
    }
    failures = 0
    for name in sections:
        print(f"\n== {name}")
        try:
            detail = runners[name]()
            print(f"  ok: {detail}")
            log(sb, name, True, detail)
        except Exception as e:
            failures += 1
            traceback.print_exc()
            log(sb, name, False, f"{e.__class__.__name__}: {e}")
    print(f"\nDone: {len(sections) - failures}/{len(sections)} sections ok")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
