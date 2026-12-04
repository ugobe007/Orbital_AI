"""Venue templates for the live floor: a warehouse, hotel, hospital, restaurant, factory and airport.

Every venue is the same 24 x 16 m floor (so grids, the forklift planner and the cameras keep
their sizes), with its own obstacles, named work points, chargers, cameras, the tasks the fleet
rotates through, who walks the floor, and where Pingcast's beacons and repeaters hang.

``apply(venue_id)`` switches the running floor: it rewrites ``config.WAREHOUSE`` and
``config.SEQUENCE_THEMES`` in place (every module holds those same objects), rebuilds the path
grid, re-seats the fleet and the crowd at the new venue's work points, and tells plugins.
Vehicles (forklifts, the truck, pallets, the cart) belong to the warehouse; the other venues have
none, so their floors carry robots and people only.

Obstacle ``kind`` sets how the map draws it and how much sound it blocks (Pingcast):
rack and room are tall and solid, machine and counter are mid-height, table and seating are low.
"""
from __future__ import annotations

import copy
import logging
import threading
from typing import Optional

from .config import SEQUENCE_THEMES, WAREHOUSE

log = logging.getLogger(__name__)

W, H = 24.0, 16.0

# How much sound each kind of obstacle stops, in dB, for Pingcast's floor model.
SOUND_LOSS_DB = {"rack": 12.0, "room": 18.0, "machine": 9.0, "counter": 5.0, "table": 2.0, "seating": 3.0}

# The warehouse as it has always been, kept from config so the default never drifts.
_WAREHOUSE_BASE = copy.deepcopy(WAREHOUSE)
_WAREHOUSE_THEMES = copy.deepcopy(SEQUENCE_THEMES)


def _cams(points: list[tuple[float, float]]) -> list[dict]:
    return [{"id": f"cam-{i + 1}", "x": x, "y": y, "coverage_m": 4.5} for i, (x, y) in enumerate(points)]


def _theme(tid: str, label: str, objective: str, verb: str, pickup: list[str], dropoff: list[str]) -> dict:
    return {"id": tid, "label": label, "objective": objective, "verb": verb, "pickup": pickup, "dropoff": dropoff}


# Beacons on a 5 m grid under the ceiling, plus the four corners: the same pattern everywhere
# except the warehouse, whose beacons follow its racks.
_GRID_BEACONS = [(x, y) for y in (2.0, 8.0, 14.0) for x in (2.0, 7.0, 12.0, 17.0, 22.0)] + \
                [(0.5, 0.5), (23.5, 0.5), (0.5, 15.5), (23.5, 15.5)]


# ── hotel ──────────────────────────────────────────────────────────────────────────────────
# Lobby and front desk on the west, a 4 m guest corridor running east between two rows of rooms,
# room service from the kitchen, towels and linen from housekeeping.
def _hotel() -> dict:
    rooms_n = [("Rooms 201-202", 8.0), ("Rooms 203-204", 12.2), ("Rooms 205-206", 16.4), ("Rooms 207-208", 20.6)]
    rooms_s = [("Rooms 101-102", 8.0), ("Rooms 103-104", 12.2), ("Rooms 105-106", 16.4), ("Rooms 107-108", 20.6)]
    obstacles = [{"id": f"N{i + 1}", "label": lab, "kind": "room", "x": x, "y": 10.0, "w": 3.4, "h": 6.0}
                 for i, (lab, x) in enumerate(rooms_n)]
    obstacles += [{"id": f"S{i + 1}", "label": lab, "kind": "room", "x": x, "y": 0.0, "w": 3.4, "h": 6.0}
                  for i, (lab, x) in enumerate(rooms_s)]
    obstacles += [
        {"id": "K", "label": "Kitchen", "kind": "room", "x": 0.0, "y": 0.0, "w": 4.4, "h": 2.4},
        {"id": "HK", "label": "Housekeeping", "kind": "room", "x": 5.0, "y": 0.0, "w": 2.6, "h": 2.4},
        {"id": "EL", "label": "Elevators", "kind": "room", "x": 5.4, "y": 13.8, "w": 2.0, "h": 2.2},
        {"id": "FD", "label": "Front desk", "kind": "counter", "x": 0.8, "y": 12.0, "w": 3.4, "h": 0.8},
        {"id": "L1", "label": "Lobby seating", "kind": "seating", "x": 1.0, "y": 5.0, "w": 1.8, "h": 1.0},
        {"id": "L2", "label": "Lobby seating", "kind": "seating", "x": 4.0, "y": 5.0, "w": 1.8, "h": 1.0},
    ]
    doors = [(f"Room {n}", x + 1.7, 9.4) for n, x in zip((201, 203, 205, 207), (8.0, 12.2, 16.4, 20.6))]
    doors += [(f"Room {n}", x + 1.7, 6.6) for n, x in zip((101, 103, 105, 107), (8.0, 12.2, 16.4, 20.6))]
    stations = [{"id": "Front desk", "x": 2.5, "y": 11.2, "kind": "desk"},
                {"id": "Lobby", "x": 3.5, "y": 8.0, "kind": "lobby"},
                {"id": "Elevators", "x": 6.4, "y": 13.0, "kind": "lift"},
                {"id": "Kitchen", "x": 2.2, "y": 3.3, "kind": "kitchen"},
                {"id": "Housekeeping", "x": 6.3, "y": 3.3, "kind": "store"}]
    stations += [{"id": n, "x": x, "y": y, "kind": "room"} for n, x, y in doors]
    rooms = [n for n, _, _ in doors]
    return {
        "name": "Harbor Hotel, guest floor", "short": "Hotel", "obstacles": obstacles, "stations": stations,
        "charge_stations": [{"id": "chg-1", "x": 1.0, "y": 15.0}, {"id": "chg-2", "x": 23.4, "y": 8.0}],
        "cameras": _cams([(3.0, 4.0), (3.0, 12.0), (9.5, 8.0), (14.0, 8.0), (18.5, 8.0), (22.5, 8.0)]),
        "people_roles": ["guest", "housekeeper", "concierge"],
        "themes": [
            _theme("roomservice", "Room service", "Run meals from the kitchen to guest rooms while they're hot.",
                   "Deliver meal", ["Kitchen"], rooms),
            _theme("amenities", "Amenity runs", "Bring towels, toiletries and pillows from housekeeping to rooms.",
                   "Deliver amenities", ["Housekeeping"], rooms),
            _theme("luggage", "Luggage", "Carry arriving guests' bags from the front desk to their rooms.",
                   "Carry luggage", ["Front desk", "Lobby"], rooms),
            _theme("laundry", "Laundry pickup", "Collect used linen from rooms and take it to housekeeping.",
                   "Collect linen", rooms, ["Housekeeping"]),
            _theme("concierge", "Guest guiding", "Walk guests from the elevators and lobby to the front desk.",
                   "Guide guest", ["Elevators", "Lobby"], ["Front desk"]),
        ],
        "pingcast": {"beacons": _GRID_BEACONS,
                     "repeaters": [(4.2, 8.0), (11.8, 8.0), (16.0, 8.0), (20.2, 8.0), (4.6, 3.0)], "handheld": (3.5, 9.5)},
    }


# ── hospital ───────────────────────────────────────────────────────────────────────────────
# A ward: patient rooms along the north of a 4 m corridor, pharmacy, lab, supplies and an
# isolation room to the south, the nurse station and food services at the west end.
def _hospital() -> dict:
    rooms = [("Rooms 1-2", 6.4), ("Rooms 3-4", 10.8), ("Rooms 5-6", 15.2), ("Rooms 7-8", 19.6)]
    obstacles = [{"id": f"P{i + 1}", "label": lab, "kind": "room", "x": x, "y": 10.0, "w": 4.0, "h": 6.0}
                 for i, (lab, x) in enumerate(rooms)]
    obstacles += [
        {"id": "PH", "label": "Pharmacy", "kind": "room", "x": 6.4, "y": 0.0, "w": 4.0, "h": 6.0},
        {"id": "LB", "label": "Lab", "kind": "room", "x": 10.8, "y": 0.0, "w": 4.0, "h": 6.0},
        {"id": "SU", "label": "Supply room", "kind": "room", "x": 15.2, "y": 0.0, "w": 4.0, "h": 6.0},
        {"id": "IS", "label": "Isolation", "kind": "room", "x": 19.6, "y": 0.0, "w": 4.4, "h": 6.0},
        {"id": "FS", "label": "Food services", "kind": "room", "x": 0.0, "y": 0.0, "w": 3.6, "h": 2.6},
        {"id": "EL", "label": "Elevators", "kind": "room", "x": 0.0, "y": 13.6, "w": 3.0, "h": 2.4},
        {"id": "NS", "label": "Nurse station", "kind": "counter", "x": 1.2, "y": 7.4, "w": 3.2, "h": 1.0},
    ]
    doors = [(f"Room {n}", x + 2.0, 9.4) for n, x in zip((1, 3, 5, 7), (6.4, 10.8, 15.2, 19.6))]
    stations = [{"id": "Nurse station", "x": 2.8, "y": 9.2, "kind": "desk"},
                {"id": "Elevators", "x": 1.5, "y": 12.9, "kind": "lift"},
                {"id": "Food services", "x": 1.8, "y": 3.4, "kind": "kitchen"},
                {"id": "Pharmacy", "x": 8.4, "y": 6.6, "kind": "store"},
                {"id": "Lab", "x": 12.8, "y": 6.6, "kind": "store"},
                {"id": "Supply room", "x": 17.2, "y": 6.6, "kind": "store"},
                {"id": "Isolation", "x": 21.8, "y": 6.6, "kind": "room"}]
    stations += [{"id": n, "x": x, "y": y, "kind": "room"} for n, x, y in doors]
    rooms_ids = [n for n, _, _ in doors]
    return {
        "name": "St. Vincent Hospital, Ward 4", "short": "Hospital", "obstacles": obstacles, "stations": stations,
        "charge_stations": [{"id": "chg-1", "x": 5.2, "y": 15.2}, {"id": "chg-2", "x": 5.2, "y": 0.8}],
        "cameras": _cams([(2.5, 5.0), (2.5, 11.0), (8.5, 8.0), (13.0, 8.0), (17.5, 8.0), (22.0, 8.0)]),
        "people_roles": ["nurse", "doctor", "visitor"],
        "themes": [
            _theme("meds", "Medication rounds", "Take medication from the pharmacy to patients and the nurse station.",
                   "Deliver medication", ["Pharmacy"], rooms_ids + ["Nurse station"]),
            _theme("samples", "Lab samples", "Carry samples from patient rooms to the lab.",
                   "Carry samples", rooms_ids + ["Nurse station"], ["Lab"]),
            _theme("supplies", "Linen and supplies", "Restock rooms with linen and supplies.",
                   "Restock", ["Supply room"], rooms_ids),
            _theme("meals", "Patient meals", "Bring meals from food services to patient rooms.",
                   "Deliver meal", ["Food services"], rooms_ids),
            _theme("disinfect", "Disinfection rounds", "Disinfect the isolation room and patient rooms.",
                   "Disinfect", ["Supply room"], ["Isolation"] + rooms_ids),
        ],
        "pingcast": {"beacons": _GRID_BEACONS,
                     "repeaters": [(5.4, 8.0), (10.6, 8.0), (15.0, 8.0), (19.4, 8.0), (4.4, 4.0)], "handheld": (3.0, 10.4)},
    }


# ── restaurant ─────────────────────────────────────────────────────────────────────────────
# A dining room of twelve tables, the kitchen pass and dish pit along the back, the bar on the
# east, the host stand at the door in the south-west corner.
def _restaurant() -> dict:
    obstacles = [
        {"id": "KT", "label": "Kitchen", "kind": "room", "x": 0.0, "y": 12.8, "w": 10.0, "h": 3.2},
        {"id": "PS", "label": "Pass", "kind": "counter", "x": 2.0, "y": 12.0, "w": 6.0, "h": 0.6},
        {"id": "DP", "label": "Dish pit", "kind": "room", "x": 10.8, "y": 13.6, "w": 2.4, "h": 2.4},
        {"id": "BR", "label": "Bar", "kind": "counter", "x": 15.0, "y": 13.2, "w": 8.0, "h": 0.8},
        {"id": "BB", "label": "Back bar", "kind": "room", "x": 15.0, "y": 15.0, "w": 9.0, "h": 1.0},
        {"id": "HS", "label": "Host stand", "kind": "counter", "x": 0.6, "y": 1.2, "w": 1.6, "h": 0.6},
    ]
    stations = [{"id": "Pass", "x": 5.0, "y": 11.3, "kind": "kitchen"},
                {"id": "Dish return", "x": 12.0, "y": 12.8, "kind": "store"},
                {"id": "Bar", "x": 19.0, "y": 12.4, "kind": "bar"},
                {"id": "Host stand", "x": 1.4, "y": 2.6, "kind": "desk"}]
    tables = []
    n = 0
    for ty in (2.2, 5.8, 9.2):
        for tx in (5.0, 9.0, 13.0, 17.0):
            n += 1
            obstacles.append({"id": f"T{n}", "label": f"Table {n}", "kind": "table", "x": tx, "y": ty, "w": 1.4, "h": 1.0})
            stations.append({"id": f"Table {n}", "x": tx + 0.7, "y": ty + 1.6, "kind": "table"})
            tables.append(f"Table {n}")
    return {
        "name": "Fulton Street Kitchen", "short": "Restaurant", "obstacles": obstacles, "stations": stations,
        "charge_stations": [{"id": "chg-1", "x": 23.3, "y": 1.0}, {"id": "chg-2", "x": 23.3, "y": 6.0}],
        "cameras": _cams([(4.0, 4.0), (12.0, 4.0), (20.0, 4.0), (4.0, 11.0), (12.0, 11.0), (20.0, 11.0)]),
        "people_roles": ["server", "guest", "host"],
        "themes": [
            _theme("running", "Food running", "Run plates from the pass to tables while they're hot.",
                   "Run food", ["Pass"], tables),
            _theme("bussing", "Bussing", "Clear plates from tables to the dish return.",
                   "Bus table", tables, ["Dish return"]),
            _theme("drinks", "Drinks", "Carry drinks from the bar to tables.",
                   "Deliver drinks", ["Bar"], tables),
            _theme("seating", "Seating guests", "Lead guests from the host stand to their table.",
                   "Seat guests", ["Host stand"], tables),
        ],
        "pingcast": {"beacons": _GRID_BEACONS,
                     "repeaters": [(9.5, 11.4), (14.6, 12.4), (3.0, 7.6), (21.0, 7.6), (11.0, 4.2)], "handheld": (3.0, 4.2)},
    }


# ── factory ────────────────────────────────────────────────────────────────────────────────
# Three production lines running east-west, raw stock racked at the east end, a QC bench and
# shipping in the north-east, the tool crib in the north-west corner.
def _factory() -> dict:
    obstacles = [
        {"id": "L1", "label": "Line 1", "kind": "machine", "x": 4.0, "y": 3.0, "w": 13.0, "h": 1.2},
        {"id": "L2", "label": "Line 2", "kind": "machine", "x": 4.0, "y": 7.4, "w": 13.0, "h": 1.2},
        {"id": "L3", "label": "Line 3", "kind": "machine", "x": 4.0, "y": 11.8, "w": 13.0, "h": 1.2},
        {"id": "RS", "label": "Raw stock", "kind": "rack", "x": 21.6, "y": 1.0, "w": 1.2, "h": 5.0},
        {"id": "QC", "label": "QC bench", "kind": "counter", "x": 19.6, "y": 9.6, "w": 2.4, "h": 1.0},
        {"id": "SH", "label": "Shipping", "kind": "room", "x": 19.0, "y": 14.6, "w": 5.0, "h": 1.4},
        {"id": "TC", "label": "Tool crib", "kind": "room", "x": 0.0, "y": 14.0, "w": 2.6, "h": 2.0},
    ]
    stations = [{"id": "Raw stock", "x": 20.4, "y": 3.5, "kind": "store"},
                {"id": "QC", "x": 20.8, "y": 11.4, "kind": "qc"},
                {"id": "Shipping", "x": 21.5, "y": 13.6, "kind": "dock"},
                {"id": "Tool crib", "x": 1.3, "y": 13.2, "kind": "store"}]
    for i, y in enumerate((3.6, 8.0, 12.4), start=1):
        stations += [{"id": f"Line {i} in", "x": 3.0, "y": y, "kind": "line"},
                     {"id": f"Line {i} out", "x": 18.0, "y": y, "kind": "line"}]
    ins, outs = [f"Line {i} in" for i in (1, 2, 3)], [f"Line {i} out" for i in (1, 2, 3)]
    return {
        "name": "Bayline Components, assembly hall", "short": "Factory", "obstacles": obstacles, "stations": stations,
        "charge_stations": [{"id": "chg-1", "x": 0.8, "y": 0.8}, {"id": "chg-2", "x": 0.8, "y": 6.0}],
        "cameras": _cams([(4.0, 5.5), (11.0, 5.5), (18.0, 5.5), (4.0, 10.0), (11.0, 10.0), (18.0, 10.0)]),
        "people_roles": ["operator", "technician", "supervisor"],
        "themes": [
            _theme("linefeed", "Line feeding", "Feed the lines with parts from raw stock.",
                   "Feed line", ["Raw stock"], ins),
            _theme("wip", "Work in progress", "Move part-built units from one line's end to the next line.",
                   "Move WIP", outs[:2], ins[1:]),
            _theme("finished", "Finished goods", "Take finished units from the lines to the QC bench.",
                   "Take to QC", outs, ["QC"]),
            _theme("ship", "Shipping", "Take passed units from QC to shipping.",
                   "Ship", ["QC"], ["Shipping"]),
            _theme("tools", "Tool delivery", "Bring tools and fixtures from the tool crib to the lines.",
                   "Deliver tools", ["Tool crib"], ins + outs),
        ],
        "pingcast": {"beacons": _GRID_BEACONS,
                     "repeaters": [(3.2, 5.8), (17.9, 5.8), (3.2, 10.2), (17.9, 10.2), (20.0, 7.6)], "handheld": (19.0, 6.6)},
    }


# ── airport ────────────────────────────────────────────────────────────────────────────────
# A concourse: four gates with seating along the north, security, check-in, baggage make-up and
# a café along the south, a 4 m walkway between.
def _airport() -> dict:
    gates = [("A1", 5.0), ("A2", 11.0), ("A3", 17.0), ("A4", 21.5)]
    obstacles = []
    stations = []
    for gid, cx in gates:
        obstacles.append({"id": f"S{gid}", "label": f"Gate {gid} seating", "kind": "seating",
                          "x": cx - 2.0, "y": 12.4, "w": 4.0, "h": 2.6})
        obstacles.append({"id": f"C{gid}", "label": f"{gid} desk", "kind": "counter",
                          "x": cx - 1.0, "y": 10.8, "w": 2.0, "h": 0.6})
        stations.append({"id": f"Gate {gid}", "x": cx, "y": 9.8, "kind": "gate"})
    obstacles += [
        {"id": "SEC", "label": "Security", "kind": "room", "x": 0.0, "y": 0.0, "w": 5.0, "h": 4.0},
        {"id": "CHK", "label": "Check-in", "kind": "counter", "x": 7.0, "y": 2.0, "w": 5.0, "h": 0.8},
        {"id": "BAG", "label": "Baggage", "kind": "room", "x": 14.0, "y": 0.0, "w": 5.0, "h": 4.0},
        {"id": "CAF", "label": "Café", "kind": "room", "x": 20.0, "y": 0.0, "w": 4.0, "h": 4.0},
    ]
    stations += [{"id": "Security exit", "x": 2.5, "y": 4.9, "kind": "desk"},
                 {"id": "Check-in", "x": 9.5, "y": 3.7, "kind": "desk"},
                 {"id": "Baggage", "x": 16.5, "y": 4.9, "kind": "store"},
                 {"id": "Café", "x": 22.0, "y": 4.9, "kind": "kitchen"}]
    gate_ids = [f"Gate {g}" for g, _ in gates]
    return {
        "name": "SFO Terminal 2, Concourse A", "short": "Airport", "obstacles": obstacles, "stations": stations,
        "charge_stations": [{"id": "chg-1", "x": 0.6, "y": 8.0}, {"id": "chg-2", "x": 23.4, "y": 8.0}],
        "cameras": _cams([(3.0, 7.5), (8.0, 7.5), (13.0, 7.5), (18.0, 7.5), (22.5, 7.5), (11.0, 2.0)]),
        "people_roles": ["traveller", "agent", "cleaner"],
        "themes": [
            _theme("assist", "Wheelchair assist", "Take travellers who need help from security and check-in to their gate.",
                   "Assist traveller", ["Security exit", "Check-in"], gate_ids),
            _theme("bags", "Gate bags", "Carry gate-checked bags from the gates to baggage.",
                   "Carry bags", gate_ids, ["Baggage"]),
            _theme("wayfinding", "Wayfinding", "Guide travellers from security to their gate.",
                   "Guide", ["Security exit"], gate_ids),
            _theme("cafe", "Café delivery", "Deliver café orders to travellers waiting at the gates.",
                   "Deliver order", ["Café"], gate_ids),
            _theme("cleaning", "Cleaning rounds", "Clean the gate areas between flights.",
                   "Clean", gate_ids, gate_ids),
        ],
        "pingcast": {"beacons": _GRID_BEACONS,
                     "repeaters": [(5.0, 8.0), (11.0, 8.0), (17.0, 8.0), (21.5, 8.0), (13.0, 5.0)], "handheld": (8.0, 7.0)},
    }


def _warehouse() -> dict:
    base = copy.deepcopy(_WAREHOUSE_BASE)
    obstacles = [{**r, "label": f"Rack {r['id']}", "kind": "rack"} for r in base.pop("racks")]
    return {**base, "short": "Warehouse", "obstacles": obstacles, "vehicles": True,
            "people_roles": ["picker", "supervisor", "maintenance"], "themes": copy.deepcopy(_WAREHOUSE_THEMES),
            "pingcast": None}     # None: Pingcast keeps its own warehouse layout


VENUES: dict[str, dict] = {
    "warehouse": _warehouse(), "hotel": _hotel(), "hospital": _hospital(),
    "restaurant": _restaurant(), "factory": _factory(), "airport": _airport(),
}
ORDER = ["warehouse", "hotel", "hospital", "restaurant", "factory", "airport"]

_lock = threading.Lock()
current: str = "warehouse"
_listeners: list = []


def on_change(fn) -> None:
    """Call ``fn(venue_id)`` after every switch (plugins rebuild their own floor models)."""
    _listeners.append(fn)


def summary() -> dict:
    return {"current": current, "venues": [{"id": v, "name": VENUES[v]["name"], "short": VENUES[v]["short"],
                                            "vehicles": bool(VENUES[v].get("vehicles"))} for v in ORDER]}


def layout(venue_id: str) -> dict:
    """The venue as ``config.WAREHOUSE`` holds it: obstacles go in as ``racks`` (with their kind
    and label), so every module that keeps clear of racks keeps clear of them."""
    v = VENUES[venue_id]
    out = {k: copy.deepcopy(val) for k, val in v.items() if k not in ("obstacles", "themes", "pingcast")}
    out.update({"width_m": W, "height_m": H, "racks": copy.deepcopy(v["obstacles"]), "venue": venue_id})
    out.setdefault("dock", None)
    out.setdefault("dock_lanes", [])
    out.setdefault("yard_m", 0.0)
    out.setdefault("vehicles", False)
    return out


def apply(venue_id: str) -> None:
    """Switch the running floor to ``venue_id``. Safe to call from the event loop between ticks."""
    global current
    if venue_id not in VENUES:
        raise KeyError(venue_id)
    with _lock:
        WAREHOUSE.clear()
        WAREHOUSE.update(layout(venue_id))
        SEQUENCE_THEMES[:] = copy.deepcopy(VENUES[venue_id]["themes"])
        current = venue_id
        from . import pathing, simulator
        pathing.rebuild()
        simulator.reset_floor()
    log.info("venue switched to %s", venue_id)
    for fn in list(_listeners):
        try:
            fn(venue_id)
        except Exception:                      # a plugin's rebuild must not break the switch
            log.exception("venue listener failed")


def pingcast_layout(venue_id: Optional[str] = None) -> Optional[dict]:
    """Beacon and repeater spots for Pingcast, or None for its own warehouse layout."""
    return VENUES[venue_id or current].get("pingcast")
