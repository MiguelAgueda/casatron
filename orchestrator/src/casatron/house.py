"""The `house:` config section: the floor plan the dollhouse page draws.

Plan units are arbitrary "house units"; each floor has its own origin at its
top-left corner, x to the right and y down the page. Floors stack in list
order (ground first): `offset` shifts a floor in plan relative to the first
floor's origin and `lift` raises it.

Placements tie configured devices to rooms. An AC sits on one of the room's
walls, `at` units from the room's top/left corner along that wall. A light
group lists its fixtures by Z2M light name, in floor coordinates. A motion
light (`{ motion: stairs, room: stairs }`) only names its room. `planned`
entries are drawings only: nothing here subscribes to, schedules or commands
anything.
"""
from __future__ import annotations

from dataclasses import dataclass

from casatron.config import ConfigError

WALLS = ("left", "right", "top", "bottom")
RISES = ("+x", "-x", "+y", "-y")
EPS = 1e-6

Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class Room:
    id: str
    name: str
    rect: Rect
    label_at: tuple[float, float] | None


@dataclass(frozen=True)
class Stair:
    rect: Rect
    rises: str
    visible_from: float
    # A room (on any floor) that tapping this stair opens: the upstairs half
    # of a stairwell drawn as a room downstairs.
    room: str | None = None
    # How high the flight climbs, drawn as solid steps (0: flat on the floor).
    climb: float = 0.0


@dataclass(frozen=True)
class Opening:
    along: str
    at: float
    start: float
    end: float


@dataclass(frozen=True)
class Decor:
    kind: str
    room: str
    wall: str
    start: float
    end: float


@dataclass(frozen=True)
class Floor:
    id: str
    size: tuple[float, float]
    offset: tuple[float, float]
    lift: float
    rooms: tuple[Room, ...]
    stairs: tuple[Stair, ...]
    openings: tuple[Opening, ...]
    decor: tuple[Decor, ...]


@dataclass(frozen=True)
class Placement:
    kind: str
    ref: str | None
    room: str
    wall: str | None
    at: float | None
    fixtures: tuple[tuple[str, float, float], ...]


@dataclass(frozen=True)
class House:
    floors: tuple[Floor, ...]
    devices: tuple[Placement, ...]
    planned: tuple[Placement, ...]

    def to_json(self) -> dict:
        return {
            "floors": [{
                "id": f.id, "size": list(f.size), "offset": list(f.offset), "lift": f.lift,
                "rooms": [{"id": r.id, "name": r.name, "rect": list(r.rect),
                           "label_at": list(r.label_at) if r.label_at else None} for r in f.rooms],
                "stairs": [{"rect": list(s.rect), "rises": s.rises,
                            "visible_from": s.visible_from, "room": s.room,
                            "climb": s.climb}
                           for s in f.stairs],
                "openings": [{"along": o.along, "at": o.at, "from": o.start, "to": o.end}
                             for o in f.openings],
                "decor": [{"kind": d.kind, "room": d.room, "wall": d.wall,
                           "from": d.start, "to": d.end} for d in f.decor],
            } for f in self.floors],
            "devices": [_placement_json(p) for p in self.devices],
            "planned": [_placement_json(p) for p in self.planned],
        }


def _placement_json(p: Placement) -> dict:
    if p.kind == "ac":
        return {"kind": "ac", "ref": p.ref, "room": p.room, "wall": p.wall, "at": p.at}
    if p.kind == "motion":
        return {"kind": "motion", "ref": p.ref, "room": p.room}
    return {"kind": "lights", "ref": p.ref, "room": p.room,
            "fixtures": {n: [x, y] for n, x, y in p.fixtures}}


# --- parsing ------------------------------------------------------------------


def _num(v: object, ctx: str) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ConfigError(f"{ctx}: must be a number, got {v!r}")
    return float(v) if isinstance(v, float) else v


def _nums(v: object, n: int, ctx: str) -> tuple:
    if not isinstance(v, (list, tuple)) or len(v) != n:
        raise ConfigError(f"{ctx}: must be a list of {n} numbers, got {v!r}")
    return tuple(_num(x, ctx) for x in v)


def _rect(v: object, ctx: str) -> Rect:
    r = _nums(v, 4, ctx)
    if r[2] <= 0 or r[3] <= 0:
        raise ConfigError(f"{ctx}: width and height must be positive")
    return r


def _within(r: Rect, w: float, h: float) -> bool:
    return r[0] >= -EPS and r[1] >= -EPS and r[0] + r[2] <= w + EPS and r[1] + r[3] <= h + EPS


def _list(raw: dict, key: str, ctx: str) -> list:
    v = raw.get(key) or []
    if not isinstance(v, list):
        raise ConfigError(f"{ctx}.{key}: must be a list")
    return v


def _dict(v: object, ctx: str) -> dict:
    if not isinstance(v, dict):
        raise ConfigError(f"{ctx}: must be a mapping")
    return v


def _wall(raw: dict, room: Room, ctx: str) -> tuple[str, float]:
    wall = raw.get("wall")
    if wall not in WALLS:
        raise ConfigError(f"{ctx}: wall must be one of {', '.join(WALLS)}, got {wall!r}")
    at = _num(raw.get("at"), f"{ctx}.at")
    length = room.rect[3] if wall in ("left", "right") else room.rect[2]
    if not -EPS <= at <= length + EPS:
        raise ConfigError(f"{ctx}: at {at} is outside the wall (length {length:g}) "
                          f"of room {room.id!r}")
    return wall, at


def _floor(raw: object, ctx: str, rooms_seen: dict[str, Room]) -> Floor:
    raw = _dict(raw, ctx)
    fid = raw.get("id")
    if not fid:
        raise ConfigError(f"{ctx}: missing id")
    w, h = _nums(raw.get("size"), 2, f"{ctx}.size")
    if w <= 0 or h <= 0:
        raise ConfigError(f"{ctx}.size: must be positive")
    rooms = []
    for i, r in enumerate(_list(raw, "rooms", ctx)):
        rctx = f"{ctx}.rooms[{i}]"
        r = _dict(r, rctx)
        rid = r.get("id")
        if not rid:
            raise ConfigError(f"{rctx}: missing id")
        if rid in rooms_seen:
            raise ConfigError(f"{rctx}: duplicate room id {rid!r}")
        rect = _rect(r.get("rect"), f"{rctx}.rect")
        if not _within(rect, w, h):
            raise ConfigError(f"{rctx}: room {rid!r} lies outside floor {fid!r}")
        label_at = r.get("label_at")
        room = Room(id=rid, name=str(r.get("name", rid)), rect=rect,
                    label_at=_nums(label_at, 2, f"{rctx}.label_at") if label_at is not None else None)
        rooms_seen[rid] = room
        rooms.append(room)
    stairs = []
    for i, s in enumerate(_list(raw, "stairs", ctx)):
        sctx = f"{ctx}.stairs[{i}]"
        s = _dict(s, sctx)
        rect = _rect(s.get("rect"), f"{sctx}.rect")
        if not _within(rect, w, h):
            raise ConfigError(f"{sctx}: stair lies outside floor {fid!r}")
        rises = s.get("rises")
        if rises not in RISES:
            raise ConfigError(f"{sctx}: rises must be one of {', '.join(RISES)}, got {rises!r}")
        vf = _num(s.get("visible_from", 0), f"{sctx}.visible_from")
        if not 0 <= vf < 1:
            raise ConfigError(f"{sctx}: visible_from must be in [0, 1)")
        room = s.get("room")
        if room is not None and not isinstance(room, str):
            raise ConfigError(f"{sctx}: room must be a room id, got {room!r}")
        climb = _num(s.get("climb", 0), f"{sctx}.climb")
        if climb < 0:
            raise ConfigError(f"{sctx}: climb must be >= 0")
        stairs.append(Stair(rect=rect, rises=rises, visible_from=vf, room=room, climb=climb))
    openings = []
    for i, o in enumerate(_list(raw, "openings", ctx)):
        octx = f"{ctx}.openings[{i}]"
        o = _dict(o, octx)
        if o.get("along") not in ("x", "y"):
            raise ConfigError(f"{octx}: along must be x or y")
        openings.append(Opening(along=o["along"], at=_num(o.get("at"), f"{octx}.at"),
                                start=_num(o.get("from"), f"{octx}.from"),
                                end=_num(o.get("to"), f"{octx}.to")))
    decor = []
    local = {r.id: r for r in rooms}
    for i, d in enumerate(_list(raw, "decor", ctx)):
        dctx = f"{ctx}.decor[{i}]"
        d = _dict(d, dctx)
        if d.get("kind") != "tv":
            raise ConfigError(f"{dctx}: kind must be tv")
        if d.get("room") not in local:
            raise ConfigError(f"{dctx}: unknown room {d.get('room')!r} on floor {fid!r}")
        if d.get("wall") not in WALLS:
            raise ConfigError(f"{dctx}: wall must be one of {', '.join(WALLS)}")
        decor.append(Decor(kind="tv", room=d["room"], wall=d["wall"],
                           start=_num(d.get("from"), f"{dctx}.from"),
                           end=_num(d.get("to"), f"{dctx}.to")))
    offset = _nums(raw.get("offset", [0, 0]), 2, f"{ctx}.offset")
    lift = _num(raw.get("lift", 0), f"{ctx}.lift")
    return Floor(id=fid, size=(w, h), offset=offset, lift=lift, rooms=tuple(rooms),
                 stairs=tuple(stairs), openings=tuple(openings), decor=tuple(decor))


def _placement(raw: object, ctx: str, rooms: dict[str, Room], unit_ids: set[str],
               groups: dict[str, tuple[str, ...]], planned: bool,
               motion_ids: set[str] | frozenset[str] = frozenset()) -> Placement:
    raw = _dict(raw, ctx)
    if planned:
        kind, ref = raw.get("kind"), None
        if kind not in ("ac", "lights"):
            raise ConfigError(f"{ctx}: kind must be ac or lights, got {kind!r}")
    else:
        if sum(k in raw for k in ("unit", "lights", "motion")) != 1:
            raise ConfigError(f"{ctx}: give exactly one of unit, lights or motion")
        if "unit" in raw:
            kind, ref = "ac", raw["unit"]
            if ref not in unit_ids:
                raise ConfigError(f"{ctx}: unknown unit {ref!r}")
        elif "motion" in raw:
            kind, ref = "motion", raw["motion"]
            if ref not in motion_ids:
                raise ConfigError(f"{ctx}: unknown motion light {ref!r}")
        else:
            kind, ref = "lights", raw["lights"]
            if ref not in groups:
                raise ConfigError(f"{ctx}: unknown light group {ref!r}")
    room = rooms.get(raw.get("room"))
    if room is None:
        raise ConfigError(f"{ctx}: unknown room {raw.get('room')!r}")
    wall = at = None
    fixtures: list[tuple[str, float, float]] = []
    if kind == "ac":
        wall, at = _wall(raw, room, ctx)
    elif kind == "lights" and not planned:
        fx = _dict(raw.get("fixtures") or {}, f"{ctx}.fixtures")
        x0, y0, w, h = room.rect
        for name, pos in fx.items():
            if name not in groups[ref]:
                raise ConfigError(f"{ctx}.fixtures: {name!r} is not a light in group {ref!r}")
            x, y = _nums(pos, 2, f"{ctx}.fixtures.{name}")
            if not (x0 - EPS <= x <= x0 + w + EPS and y0 - EPS <= y <= y0 + h + EPS):
                raise ConfigError(f"{ctx}.fixtures: {name!r} at ({x:g}, {y:g}) is outside "
                                  f"room {room.id!r}")
            fixtures.append((name, x, y))
    return Placement(kind=kind, ref=ref, room=room.id, wall=wall, at=at, fixtures=tuple(fixtures))


def parse_house(raw: object, unit_ids: set[str], groups: dict[str, tuple[str, ...]],
                motion_ids: set[str] | frozenset[str] = frozenset()) -> House:
    """Validate the raw `house:` mapping. Raises ConfigError naming the bad path."""
    raw = _dict(raw, "house")
    floors_raw = _list(raw, "floors", "house")
    if not floors_raw:
        raise ConfigError("house.floors: at least one floor is required")
    rooms: dict[str, Room] = {}
    floors, floor_ids = [], set()
    for i, f in enumerate(floors_raw):
        floor = _floor(f, f"house.floors[{i}]", rooms)
        if floor.id in floor_ids:
            raise ConfigError(f"house.floors[{i}]: duplicate floor id {floor.id!r}")
        floor_ids.add(floor.id)
        floors.append(floor)
    for i, floor in enumerate(floors):
        for j, s in enumerate(floor.stairs):
            if s.room is not None and s.room not in rooms:
                raise ConfigError(f"house.floors[{i}].stairs[{j}]: unknown room {s.room!r}")
    devices, placed = [], set()
    for i, d in enumerate(_list(raw, "devices", "house")):
        p = _placement(d, f"house.devices[{i}]", rooms, unit_ids, groups, planned=False,
                       motion_ids=motion_ids)
        if p.ref in placed:
            raise ConfigError(f"house.devices[{i}]: {p.ref!r} is placed twice")
        placed.add(p.ref)
        devices.append(p)
    planned = [_placement(d, f"house.planned[{i}]", rooms, unit_ids, groups, planned=True)
               for i, d in enumerate(_list(raw, "planned", "house"))]
    return House(floors=tuple(floors), devices=tuple(devices), planned=tuple(planned))
