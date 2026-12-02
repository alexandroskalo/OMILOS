#!/usr/bin/env python3
"""
GLOAM - a 2-4 player LAN game of light, greed and nerve, built on lanplay.

The arena is dark. Embers lie scattered in the gloom. Carry them home to your hearth
to bank them... but every ember you carry makes your lantern burn brighter, and a
brighter lantern means everyone can see you coming, from further away. Dash into a
glowing rival to knock half their haul out of their hands. Most embers banked when
the clock runs out wins.

    python gloam.py                     menu: type your name, [F1] host, or IP + ENTER to join
    python gloam.py --host --name Ann   host immediately
    python gloam.py --join 192.168.1.20

Controls   WASD / arrows = move     SPACE or SHIFT = dash (tackle)
           ENTER = start the match (host, in the lobby)     ESC = leave

How it uses lanplay (see the lanplay README, section 4)
  * Host-authoritative. Clients send inputs; the host runs the only real simulation.
  * Shared randomness: the host sends a seed and every machine builds the *same* map
    from it (own tiny PRNG, so even different Python versions agree).
  * Hidden information: the host builds a different snapshot for every player and sends
    it with `net.send(snapshot, to=peer)`. Players you cannot see are simply never sent
    to you, so the fog of war cannot be cheated by reading packets.
  * Lifecycle: lobby -> countdown -> play -> results -> lobby, all driven by the host.

Everything that is a game rule lives in `World` (pure Python, no pygame, no sockets), so
it can be tested headless. `HostGame` / `ClientGame` are the thin glue between lanplay and
the world; `Renderer` is the only code that touches pygame.
"""
import argparse
import math
import random
import time

GAME_ID = "gloam"
MAX_PLAYERS = 4
NAME_MAX = 12
HOST_ID = 0

# ----------------------------------------------------------------------------
# Tuning
# ----------------------------------------------------------------------------
CELL = 40
COLS, ROWS = 24, 15
W, H = COLS * CELL, ROWS * CELL          # 960 x 600; row 0 doubles as the HUD bar

PLAYER_R = 11
BASE_SPEED, SPEED_PER_LOAD, MIN_SPEED = 170.0, 7.0, 95.0
ACCEL, STUN_FRICTION = 11.0, 5.0
DASH_SPEED, DASH_TIME, DASH_CD = 540.0, 0.20, 1.7
KNOCKBACK = 360.0
STUN_TIME, INV_TIME = 0.9, 1.6

MAX_LOAD = 12
LIGHT_BASE, LIGHT_PER_LOAD, LIGHT_MAX = 100.0, 15.0, 300.0   # lantern radius grows with load
EMBER_GLOW, BRIGHT_GLOW, BRIGHT_VALUE = 34.0, 190.0, 3
PICK_R = PLAYER_R + 9
HEARTH_R = 36.0
BANK_EVERY = 0.16                         # seconds per ember banked while standing at the hearth

INITIAL_EMBERS, NORMAL_TARGET = 12, 16
SPAWN_EVERY, BRIGHT_EVERY = 1.1, 16.0
COUNTDOWN, ROUND_TIME, OVER_TIME = 3.0, 100.0, 9.0
SUBSTEP = 1 / 60
STATE_HZ, INPUT_HZ = 40, 60

NO_INPUT = {"dx": 0, "dy": 0, "dash": False}
GLOBAL_FX = {"alert", "over"}             # effects every player is told about

COLORS = [(255, 176, 64), (80, 200, 255), (255, 96, 170), (140, 230, 100)]
HEARTH_CELLS = [(2, 2), (21, 12), (21, 2), (2, 12)]   # (col, row) per slot: opposite corners first


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def clean_name(n, fallback="Player"):
    n = "".join(ch for ch in str(n) if ch.isprintable()).strip()[:NAME_MAX]
    return n or fallback


class Rng:
    """Tiny deterministic PRNG (mulberry32). random.Random's helpers can change between
    Python versions; plain integer maths cannot, so every machine builds the same map."""

    def __init__(self, seed):
        self.s = int(seed) & 0xFFFFFFFF

    def rand(self):
        m = 0xFFFFFFFF
        self.s = (self.s + 0x6D2B79F5) & m
        t = self.s
        t = ((t ^ (t >> 15)) * (t | 1)) & m
        t = t ^ ((t + (((t ^ (t >> 7)) * (t | 61)) & m)) & m)
        return ((t ^ (t >> 14)) & m) / 4294967296.0

    def randint(self, a, b):
        return a + int(self.rand() * (b - a + 1))


# ----------------------------------------------------------------------------
# The map: built from a seed, identical on every machine
# ----------------------------------------------------------------------------
def hearth_pos(slot):
    c, r = HEARTH_CELLS[slot % len(HEARTH_CELLS)]
    return (c + 0.5) * CELL, (r + 0.5) * CELL


def cell_solid(g, c, r):
    return c < 0 or r < 0 or c >= COLS or r >= ROWS or g[r][c] == 1


def _flood(g, start):
    seen, stack = {start}, [start]
    while stack:
        c, r = stack.pop()
        for nc, nr in ((c + 1, r), (c - 1, r), (c, r + 1), (c, r - 1)):
            if (nc, nr) not in seen and not cell_solid(g, nc, nr):
                seen.add((nc, nr))
                stack.append((nc, nr))
    return seen


def _try_grid(rng):
    g = [[1 if (r in (0, ROWS - 1) or c in (0, COLS - 1)) else 0 for c in range(COLS)]
         for r in range(ROWS)]

    def put(r, c):                        # mirror into all four quadrants => a fair arena
        for rr, cc in {(r, c), (r, COLS - 1 - c), (ROWS - 1 - r, c), (ROWS - 1 - r, COLS - 1 - c)}:
            g[rr][cc] = 1

    for _ in range(11):                   # random wall segments in one quadrant
        r, c = rng.randint(1, 7), rng.randint(1, 11)
        ln, horiz = rng.randint(2, 5), rng.rand() < 0.5
        for i in range(ln):
            rr, cc = (r, c + i) if horiz else (r + i, c)
            if 1 <= rr <= 7 and 1 <= cc <= 11:
                put(rr, cc)
    for hc, hr in HEARTH_CELLS:           # keep every hearth's surroundings clear
        for dr in (-1, 0, 1):
            for dc in (-1, 0, 1):
                g[hr + dr][hc + dc] = 0
    reach = _flood(g, HEARTH_CELLS[0])
    if any(h not in reach for h in HEARTH_CELLS):
        return None                       # a wall split the arena: try the next variation
    for r in range(ROWS):                 # seal off unreachable pockets
        for c in range(COLS):
            if not g[r][c] and (c, r) not in reach:
                g[r][c] = 1
    open_cells = sum(1 for r in range(1, ROWS - 1) for c in range(1, COLS - 1) if not g[r][c])
    return g if open_cells >= 0.6 * (COLS - 2) * (ROWS - 2) else None


def make_grid(seed):
    for attempt in range(60):
        g = _try_grid(Rng(int(seed) + attempt * 7919))
        if g is not None:
            return g
    return [[1 if (r in (0, ROWS - 1) or c in (0, COLS - 1)) else 0 for c in range(COLS)]
            for r in range(ROWS)]


def circle_rect(x, y, rad, rect):
    """Push a circle out of a rectangle. Returns the corrected (x, y)."""
    rx, ry, rw, rh = rect
    cx = min(max(x, rx), rx + rw)
    cy = min(max(y, ry), ry + rh)
    dx, dy = x - cx, y - cy
    d2 = dx * dx + dy * dy
    if d2 >= rad * rad:
        return x, y
    if d2 > 1e-9:
        d = math.sqrt(d2)
        n = rad - d
        return x + dx / d * n, y + dy / d * n
    l, r_, t, b = x - rx, rx + rw - x, y - ry, ry + rh - y   # centre inside: leave by nearest side
    m = min(l, r_, t, b)
    if m == l:
        return rx - rad, y
    if m == r_:
        return rx + rw + rad, y
    if m == t:
        return x, ry - rad
    return x, ry + rh + rad


def push_out(g, x, y, rad):
    """Push a circle out of solid cells. Returns (x, y, moved_x, moved_y)."""
    ox, oy = x, y
    c0, c1 = int((x - rad) // CELL), int((x + rad) // CELL)
    r0, r1 = int((y - rad) // CELL), int((y + rad) // CELL)
    for _ in range(2):
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                if cell_solid(g, c, r):
                    x, y = circle_rect(x, y, rad, (c * CELL, r * CELL, CELL, CELL))
    return x, y, x - ox, y - oy


def line_clear(g, x0, y0, x1, y1):
    """True if no wall lies between the two points (light does not go through walls)."""
    dx, dy = x1 - x0, y1 - y0
    n = int(math.hypot(dx, dy) // 8) + 1
    for i in range(1, n):
        t = i / n
        if cell_solid(g, int((x0 + dx * t) // CELL), int((y0 + dy * t) // CELL)):
            return False
    return True


def light_of(p):
    """Lantern radius: the more you carry, the further you see - and the further you are seen."""
    return min(LIGHT_MAX, LIGHT_BASE + LIGHT_PER_LOAD * p["load"])


def sees(g, a, b):
    """Two players see each other inside the bigger of their two lights, with a clear line."""
    d = math.hypot(a["x"] - b["x"], a["y"] - b["y"])
    return d <= max(light_of(a), light_of(b)) and line_clear(g, a["x"], a["y"], b["x"], b["y"])


# ----------------------------------------------------------------------------
# Movement (shared by everything that moves a tank-like player)
# ----------------------------------------------------------------------------
def new_player(name, slot):
    return {"name": name, "slot": slot, "active": False,
            "x": -100.0, "y": -100.0, "vx": 0.0, "vy": 0.0, "fx": 1.0, "fy": 0.0,
            "load": 0, "banked": 0, "dash_t": 0.0, "dash_cd": 0.0, "stun": 0.0, "inv": 0.0,
            "banking": False, "bank_t": 0.0, "ev": 0}


def step_player(p, ix, iy, dt, grid, stunned=False):
    m = math.hypot(ix, iy)
    if m > 0:
        ix, iy = ix / m, iy / m
        if not stunned:
            p["fx"], p["fy"] = ix, iy
    if p["dash_t"] > 0:
        p["vx"], p["vy"] = p["fx"] * DASH_SPEED, p["fy"] * DASH_SPEED
    else:
        sp = max(MIN_SPEED, BASE_SPEED - SPEED_PER_LOAD * p["load"])
        k = min(1.0, (STUN_FRICTION if stunned else ACCEL) * dt)
        p["vx"] += (ix * sp - p["vx"]) * k
        p["vy"] += (iy * sp - p["vy"]) * k
    p["x"] += p["vx"] * dt
    p["y"] += p["vy"] * dt
    x, y, mx, my = push_out(grid, p["x"], p["y"], PLAYER_R)
    d = math.hypot(mx, my)
    if d > 1e-6:
        nx, ny = mx / d, my / d
        vn = p["vx"] * nx + p["vy"] * ny
        if vn < 0:                         # slide along the wall instead of sticking to it
            p["vx"] -= vn * nx
            p["vy"] -= vn * ny
            if p["dash_t"] > 0 and -vn > DASH_SPEED * 0.5:
                p["dash_t"] = 0.0          # slammed head-on into a wall
    p["x"], p["y"] = x, y


# ----------------------------------------------------------------------------
# The rules. Only the host runs this.
# ----------------------------------------------------------------------------
class World:
    def __init__(self, rng=None):
        self.rng = rng or random.Random()
        self.players = {}                  # int id -> player dict
        self.inputs = {}                   # int id -> sanitised input
        self.phase = "lobby"               # lobby | countdown | play | over
        self.timer = 0.0
        self.seed = 0
        self.grid = make_grid(0)
        self.spawn_cells = []
        self.embers = {}                   # int id -> {"x","y","v"}
        self.eid = 0
        self.spawned = 0                   # total ember value ever spawned (for conservation tests)
        self.spawn_t = self.bright_t = 0.0
        self.events = []                   # (seq, kind, x, y, arg)
        self.ev_seq = 0
        self.roster_dirty = True
        self.note = ""

    # -- roster ---------------------------------------------------------
    def add_player(self, pid, name):
        if pid in self.players:
            return
        used = {p["slot"] for p in self.players.values()}
        slot = next((s for s in range(MAX_PLAYERS) if s not in used), len(used) % MAX_PLAYERS)
        self.players[pid] = new_player(clean_name(name, "Player %d" % (pid + 1)), slot)
        self.players[pid]["ev"] = self.ev_seq
        self.roster_dirty = True

    def remove_player(self, pid):
        if self.players.pop(pid, None) is None:
            return
        self.inputs.pop(pid, None)
        self.roster_dirty = True
        if self.phase in ("countdown", "play") and len(self.active_ids()) < 2:
            self._abort("Not enough players - back to the lobby.")

    def active_ids(self):
        return [pid for pid, p in self.players.items() if p["active"]]

    def _active(self):
        return [(pid, p) for pid, p in self.players.items() if p["active"]]

    def roster_map(self):
        return {pid: {"name": p["name"], "slot": p["slot"]} for pid, p in self.players.items()}

    def roster_msg(self):
        return {"t": "roster", "players": {str(pid): v for pid, v in self.roster_map().items()}}

    def set_input(self, pid, m):
        if pid not in self.players or not isinstance(m, dict):
            return

        def sgn(v):
            try:
                v = float(v)
            except (TypeError, ValueError):
                return 0
            return 1 if v > 0.3 else -1 if v < -0.3 else 0

        self.inputs[pid] = {"dx": sgn(m.get("dx")), "dy": sgn(m.get("dy")), "dash": bool(m.get("dash"))}

    # -- lifecycle ------------------------------------------------------
    def start_match(self, seed=None):
        if self.phase != "lobby" or len(self.players) < 2:
            return False
        self.seed = self.rng.getrandbits(31) if seed is None else int(seed) & 0x7FFFFFFF
        self.grid = make_grid(self.seed)
        hearths = [hearth_pos(s) for s in range(MAX_PLAYERS)]
        self.spawn_cells = [(c, r) for r in range(1, ROWS - 1) for c in range(1, COLS - 1)
                            if not self.grid[r][c]
                            and all(math.hypot((c + .5) * CELL - hx, (r + .5) * CELL - hy) > 3.2 * CELL
                                    for hx, hy in hearths)]
        self.embers.clear()
        self.spawned = 0
        self.note = ""
        for p in self.players.values():
            hx, hy = hearth_pos(p["slot"])
            p.update(active=True, x=hx, y=hy, vx=0.0, vy=0.0, load=0, banked=0, dash_t=0.0,
                     dash_cd=0.0, stun=0.0, inv=0.0, banking=False, bank_t=0.0)
            ang = math.atan2(H / 2 - hy, W / 2 - hx)
            p["fx"], p["fy"] = math.cos(ang), math.sin(ang)
        self.inputs = {}
        for _ in range(INITIAL_EMBERS):
            self._spawn_ember()
        self.phase, self.timer = "countdown", COUNTDOWN
        self.spawn_t, self.bright_t = SPAWN_EVERY, BRIGHT_EVERY
        return True

    def _abort(self, note):
        self.phase, self.timer, self.note = "lobby", 0.0, note
        self.embers.clear()
        for p in self.players.values():
            p["active"] = False

    def _finish(self):
        self.phase, self.timer = "over", OVER_TIME
        self._emit("over", 0, 0)

    # -- events (visual effects shipped to the players who can see them) --
    def _emit(self, kind, x, y, arg=0):
        self.ev_seq += 1
        self.events.append((self.ev_seq, kind, round(x, 1), round(y, 1), arg))
        if len(self.events) > 300:
            del self.events[:100]

    # -- simulation -----------------------------------------------------
    def step(self, dt):
        dt = max(0.0, min(dt, 0.1))
        n = max(1, math.ceil(dt / SUBSTEP))
        for _ in range(n):
            self._tick(dt / n)

    def _tick(self, dt):
        if self.phase == "countdown":
            self.timer -= dt
            if self.timer <= 0:
                self.phase, self.timer = "play", ROUND_TIME
        elif self.phase == "play":
            self.timer -= dt
            self._move_players(dt)
            self._tackles()
            self._separate()
            self._pickups()
            self._banking(dt)
            self._spawning(dt)
            if self.timer <= 0:
                self.timer = 0.0
                self._finish()
        elif self.phase == "over":
            self.timer -= dt
            if self.timer <= 0:
                self.phase, self.timer = "lobby", 0.0
                for p in self.players.values():
                    p["active"] = False

    def _move_players(self, dt):
        for pid, p in self._active():
            inp = self.inputs.get(pid, NO_INPUT)
            p["dash_cd"] = max(0.0, p["dash_cd"] - dt)
            p["stun"] = max(0.0, p["stun"] - dt)
            p["inv"] = max(0.0, p["inv"] - dt)
            stunned = p["stun"] > 0
            ix, iy = (0, 0) if stunned else (inp["dx"], inp["dy"])
            if inp["dash"] and not stunned and p["dash_cd"] <= 0 and p["dash_t"] <= 0:
                m = math.hypot(ix, iy)
                if m > 0:                  # dash where you are steering, else where you face
                    p["fx"], p["fy"] = ix / m, iy / m
                p["dash_t"], p["dash_cd"] = DASH_TIME, DASH_CD
                self._emit("dash", p["x"], p["y"])
            step_player(p, ix, iy, dt, self.grid, stunned)
            p["dash_t"] = max(0.0, p["dash_t"] - dt)

    def _tackles(self):
        act = self._active()
        for did, d in act:
            if d["dash_t"] <= 0 or d["stun"] > 0:
                continue
            for oid, o in act:
                if oid == did or math.hypot(o["x"] - d["x"], o["y"] - d["y"]) >= 2 * PLAYER_R + 2:
                    continue
                if o["dash_t"] > 0 and o["stun"] <= 0:
                    self._clash(d, o)
                    break
                if o["inv"] > 0:
                    continue
                self._tackle(d, o)
                break

    def _clash(self, a, b):
        dx, dy = b["x"] - a["x"], b["y"] - a["y"]
        n = math.hypot(dx, dy) or 1.0
        for p, s in ((a, -1), (b, 1)):
            p["dash_t"] = 0.0
            p["vx"], p["vy"] = s * dx / n * 260, s * dy / n * 260
        self._emit("clash", (a["x"] + b["x"]) / 2, (a["y"] + b["y"]) / 2)

    def _tackle(self, d, o):
        drop = (o["load"] + 1) // 2
        o["load"] -= drop
        o["vx"], o["vy"] = d["fx"] * KNOCKBACK, d["fy"] * KNOCKBACK
        o["stun"], o["inv"], o["dash_t"] = STUN_TIME, INV_TIME, 0.0
        o["banking"], o["bank_t"] = False, 0.0
        d["dash_t"] = 0.0
        d["vx"] *= 0.2
        d["vy"] *= 0.2
        for _ in range(drop):
            self._drop_ember(o["x"], o["y"])
        self._emit("tackle", o["x"], o["y"], drop)

    def _drop_ember(self, x, y):
        a, dist = self.rng.uniform(0, math.tau), self.rng.uniform(16, 44)
        ex, ey = x + math.cos(a) * dist, y + math.sin(a) * dist
        if cell_solid(self.grid, int(ex // CELL), int(ey // CELL)):
            ex, ey = x, y
        self.eid += 1
        self.embers[self.eid] = {"x": ex, "y": ey, "v": 1}

    def _separate(self):
        act = [p for _, p in self._active()]
        for i in range(len(act)):
            for j in range(i + 1, len(act)):
                a, b = act[i], act[j]
                dx, dy = b["x"] - a["x"], b["y"] - a["y"]
                d = math.hypot(dx, dy)
                if 1e-6 < d < 2 * PLAYER_R:
                    push = (2 * PLAYER_R - d) / 2
                    ux, uy = dx / d, dy / d
                    a["x"] -= ux * push
                    a["y"] -= uy * push
                    b["x"] += ux * push
                    b["y"] += uy * push
                    for p in (a, b):
                        p["x"], p["y"], _, _ = push_out(self.grid, p["x"], p["y"], PLAYER_R)

    def _pickups(self):
        for pid, p in self._active():
            if p["stun"] > 0:
                continue
            for eid, e in list(self.embers.items()):
                if p["load"] + e["v"] <= MAX_LOAD and math.hypot(e["x"] - p["x"], e["y"] - p["y"]) < PICK_R:
                    p["load"] += e["v"]
                    del self.embers[eid]
                    self._emit("pick", e["x"], e["y"], e["v"])

    def _banking(self, dt):
        for pid, p in self._active():
            hx, hy = hearth_pos(p["slot"])
            if p["load"] > 0 and p["stun"] <= 0 and math.hypot(p["x"] - hx, p["y"] - hy) < HEARTH_R:
                p["banking"] = True
                p["bank_t"] += dt
                while p["bank_t"] >= BANK_EVERY and p["load"] > 0:
                    p["bank_t"] -= BANK_EVERY
                    p["load"] -= 1
                    p["banked"] += 1
                    self._emit("bank", hx, hy, p["slot"])
            else:
                p["banking"], p["bank_t"] = False, 0.0

    def _spawn_ember(self, value=1, near_center=False):
        cells = self.spawn_cells
        if near_center:
            cells = [(c, r) for c, r in cells if abs(c + .5 - COLS / 2) <= 4 and abs(r + .5 - ROWS / 2) <= 3] or cells
        if not cells:
            return None
        c, r = self.rng.choice(cells)
        self.eid += 1
        self.embers[self.eid] = {"x": (c + .5) * CELL + self.rng.uniform(-9, 9),
                                 "y": (r + .5) * CELL + self.rng.uniform(-9, 9), "v": value}
        self.spawned += value
        return self.eid

    def _spawning(self, dt):
        self.spawn_t -= dt
        if self.spawn_t <= 0:
            self.spawn_t = SPAWN_EVERY
            if sum(1 for e in self.embers.values() if e["v"] == 1) < NORMAL_TARGET:
                self._spawn_ember()
        self.bright_t -= dt
        if self.bright_t <= 0:
            self.bright_t = BRIGHT_EVERY
            if not any(e["v"] > 1 for e in self.embers.values()):
                if self._spawn_ember(BRIGHT_VALUE, near_center=True) is not None:
                    self._emit("alert", 0, 0)

    # -- what each player is told ----------------------------------------
    def snapshot_for(self, pid):
        """The world as `pid` is allowed to see it. Hidden things are simply left out."""
        me = self.players[pid]
        snap = {"t": "s", "seed": self.seed, "ph": self.phase, "tm": round(self.timer, 2),
                "note": self.note,
                "sc": {str(i): p["banked"] for i, p in self.players.items()},
                "me": {"x": round(me["x"], 1), "y": round(me["y"], 1),
                       "vx": round(me["vx"], 1), "vy": round(me["vy"], 1),
                       "load": me["load"], "banked": me["banked"], "dcd": round(me["dash_cd"], 2),
                       "stun": round(me["stun"], 2), "inv": round(me["inv"], 2),
                       "bank": me["banking"], "active": me["active"]},
                "pl": [], "em": [], "fx": []}
        playing = me["active"] and self.phase in ("countdown", "play", "over")
        reveal_all = self.phase == "over"
        if playing:
            reach = light_of(me)
            for oid, o in self._active():
                if oid == pid:
                    continue
                if reveal_all or o["banking"] or sees(self.grid, me, o):
                    snap["pl"].append({"id": oid, "x": round(o["x"], 1), "y": round(o["y"], 1),
                                       "vx": round(o["vx"], 1), "vy": round(o["vy"], 1),
                                       "load": o["load"], "stun": round(o["stun"], 2),
                                       "inv": round(o["inv"], 2), "bank": o["banking"],
                                       "dash": o["dash_t"] > 0})
            for eid, e in self.embers.items():
                glow = BRIGHT_GLOW if e["v"] > 1 else EMBER_GLOW
                d = math.hypot(e["x"] - me["x"], e["y"] - me["y"])
                if d <= max(reach, glow) and (e["v"] > 1 or line_clear(self.grid, me["x"], me["y"], e["x"], e["y"])):
                    snap["em"].append({"id": eid, "x": round(e["x"], 1), "y": round(e["y"], 1), "v": e["v"]})
            for seq, kind, x, y, arg in self.events:
                if seq <= me["ev"]:
                    continue
                if kind in GLOBAL_FX or math.hypot(x - me["x"], y - me["y"]) <= reach + 90:
                    snap["fx"].append([kind, x, y, arg])
        me["ev"] = self.ev_seq
        return snap


# ----------------------------------------------------------------------------
# Client-side picture of the world, rebuilt from snapshots
# ----------------------------------------------------------------------------
class View:
    def __init__(self):
        self.seed = None
        self.grid = None
        self.phase, self.timer, self.note = "lobby", 0.0, ""
        self.scores = {}
        self.roster = {}                   # int id -> {"name","slot"}
        self.me = None
        self.me_disp = None                # smoothed [x, y] we actually draw
        self.others = {}                   # int id -> state dict (only those we can see)
        self.disp = {}
        self.embers = []
        self.recv = 0.0
        self.have_state = False

    def set_roster(self, msg):
        try:
            self.roster = {int(k): {"name": clean_name(v["name"]), "slot": int(v["slot"]) % MAX_PLAYERS}
                           for k, v in msg["players"].items()}
        except (KeyError, ValueError, TypeError, AttributeError):
            pass

    def slot_of(self, pid):
        return self.roster.get(pid, {}).get("slot", 0)

    def name_of(self, pid):
        return self.roster.get(pid, {}).get("name", "?")

    def apply(self, snap, now, snap_me=False):
        """Load a snapshot. Returns the list of new effects [kind, x, y, arg]."""
        try:
            seed, phase, timer = int(snap["seed"]), str(snap["ph"]), float(snap["tm"])
            scores = {int(k): int(v) for k, v in snap["sc"].items()}
            m = snap["me"]
            me = {k: float(m[k]) for k in ("x", "y", "vx", "vy", "dcd", "stun", "inv")}
            me.update(load=int(m["load"]), banked=int(m["banked"]), bank=bool(m["bank"]), active=bool(m["active"]))
            others = {}
            for o in snap["pl"]:
                d = {k: float(o[k]) for k in ("x", "y", "vx", "vy", "stun", "inv")}
                d.update(load=int(o["load"]), bank=bool(o["bank"]), dash=bool(o["dash"]))
                others[int(o["id"])] = d
            embers = [{"id": int(e["id"]), "x": float(e["x"]), "y": float(e["y"]), "v": int(e["v"])}
                      for e in snap["em"]]
            fx = [[str(f[0]), float(f[1]), float(f[2]), float(f[3])] for f in snap["fx"]]
            note = str(snap.get("note", ""))
        except (KeyError, ValueError, TypeError, AttributeError, IndexError):
            return []
        if seed != self.seed or self.grid is None:
            self.seed, self.grid = seed, make_grid(seed)
        self.phase, self.timer, self.note = phase, timer, note
        self.scores, self.me, self.others, self.embers = scores, me, others, embers
        self.recv = now
        self.have_state = True
        self.disp = {pid: d for pid, d in self.disp.items() if pid in others}
        if snap_me or self.me_disp is None:
            self.me_disp = [me["x"], me["y"]]
        return fx

    def update(self, dt, now):
        """Ease what we draw toward the latest known positions (with a little extrapolation)."""
        age = min(max(now - self.recv, 0.0), 0.1)
        if self.me is not None:
            tx, ty = self.me["x"] + self.me["vx"] * age, self.me["y"] + self.me["vy"] * age
            d = self.me_disp
            if d is None or math.hypot(tx - d[0], ty - d[1]) > 80:
                self.me_disp = [tx, ty]
            else:
                k = 1 - math.exp(-40 * dt)
                d[0] += (tx - d[0]) * k
                d[1] += (ty - d[1]) * k
        k = 1 - math.exp(-26 * dt)
        for pid, o in self.others.items():
            tx, ty = o["x"] + o["vx"] * age, o["y"] + o["vy"] * age
            d = self.disp.get(pid)
            if d is None or math.hypot(tx - d[0], ty - d[1]) > 80:
                self.disp[pid] = [tx, ty]
            else:
                d[0] += (tx - d[0]) * k
                d[1] += (ty - d[1]) * k

    def results(self):
        """([winner ids], max score) once a match is over."""
        if not self.scores:
            return [], 0
        best = max(self.scores.values())
        return ([pid for pid, s in self.scores.items() if s == best] if best > 0 else []), best


# ----------------------------------------------------------------------------
# Glue between lanplay and the rest (no pygame in here either)
# ----------------------------------------------------------------------------
class HostGame:
    def __init__(self, net, name, ticker_cls):
        self.net = net
        self.world = World()
        self.view = View()
        self.world.add_player(HOST_ID, name)
        self.tick = ticker_cls(STATE_HZ)
        self.fx = []                       # new effects for the renderer to pick up

    def start_match(self):
        return self.world.start_match()

    def _send(self, msg, to=None):
        try:
            self.net.send(msg, to=to)
        except Exception:                  # a peer can vanish between poll() and send(); never crash the host
            pass

    def frame(self, dt, local_input, now):
        w = self.world
        for ev in self.net.poll():
            if ev.type == "connected":
                name = ev.data.get("name") if isinstance(ev.data, dict) else None
                w.add_player(ev.peer, name or "Player")
            elif ev.type == "disconnected":
                w.remove_player(ev.peer)
            elif ev.type == "message":
                m = ev.data
                if isinstance(m, dict) and m.get("t") == "in":
                    w.set_input(ev.peer, m)              # unknown message types are ignored
        w.set_input(HOST_ID, local_input)
        w.step(dt)
        if w.roster_dirty:
            w.roster_dirty = False
            self._send(w.roster_msg())
        self.view.roster = w.roster_map()
        self.fx += self.view.apply(w.snapshot_for(HOST_ID), now, snap_me=True)
        if self.tick.ready():
            for pid in list(w.players):
                if pid != HOST_ID:
                    self._send(w.snapshot_for(pid), to=pid)    # a different picture for every player
        self.view.update(dt, now)
        return []

    def close(self):
        try:
            self.net.close()
        except Exception:
            pass


class ClientGame:
    def __init__(self, net, ticker_cls):
        self.net = net
        self.view = View()
        self.tick = ticker_cls(INPUT_HZ)
        self.fx = []
        self.connected = False

    def frame(self, dt, local_input, now):
        statuses = []
        for ev in self.net.poll():
            if ev.type == "message" and isinstance(ev.data, dict):
                t = ev.data.get("t")
                if t == "s":
                    self.fx += self.view.apply(ev.data, now)
                elif t == "roster":
                    self.view.set_roster(ev.data)
            elif ev.type in ("connected", "failed", "disconnected"):
                if ev.type == "connected":
                    self.connected = True
                statuses.append((ev.type, ev.data))
        if self.connected and self.tick.ready():
            self.net.send({"t": "in", "dx": local_input["dx"], "dy": local_input["dy"],
                           "dash": local_input["dash"]})
        self.view.update(dt, now)
        return statuses

    def close(self):
        try:
            self.net.close()
        except Exception:
            pass


# ----------------------------------------------------------------------------
# Particles (pure python; the renderer just draws them)
# ----------------------------------------------------------------------------
class Particles:
    def __init__(self, rng=None):
        self.items = []                    # [x, y, vx, vy, life, maxlife, color, size]
        self.rng = rng or random.Random()

    def burst(self, x, y, n, speed, life, color, size=2):
        for _ in range(n):
            a, s = self.rng.uniform(0, math.tau), self.rng.uniform(0.25, 1.0) * speed
            lf = life * self.rng.uniform(0.6, 1.0)
            self.items.append([x, y, math.cos(a) * s, math.sin(a) * s, lf, lf, color, size])

    def update(self, dt):
        damp = math.exp(-2.5 * dt)
        for q in self.items:
            q[0] += q[2] * dt
            q[1] += q[3] * dt
            q[2] *= damp
            q[3] *= damp
            q[4] -= dt
        self.items = [q for q in self.items if q[4] > 0]

    def fx(self, kind, x, y, arg):
        if kind == "pick":
            self.burst(x, y, 8 if arg < 2 else 22, 90, 0.5, (255, 214, 120))
        elif kind == "bank":
            self.burst(x, y, 6, 120, 0.6, COLORS[int(arg) % MAX_PLAYERS], 3)
        elif kind == "tackle":
            self.burst(x, y, 16 + 4 * int(arg), 260, 0.6, (255, 240, 220), 3)
            self.burst(x, y, 8, 160, 0.5, (255, 150, 60), 3)
        elif kind == "clash":
            self.burst(x, y, 20, 230, 0.4, (200, 220, 255), 2)
        elif kind == "dash":
            self.burst(x, y, 5, 60, 0.3, (220, 230, 255))


# ----------------------------------------------------------------------------
# Rendering - the only code that touches pygame
# ----------------------------------------------------------------------------
BG = (10, 11, 16)
FOG_ALPHA = 222
FLOOR, WALL, WALL_TOP = (26, 29, 42), (112, 120, 152), (150, 160, 196)
EMBER_COL = (255, 170, 70)


class Renderer:
    def __init__(self, screen):
        import pygame
        self.pg = pygame
        self.screen = screen
        mk = pygame.font.Font
        self.f_huge, self.f_big, self.f_mid, self.f_small, self.f_tiny = (mk(None, s) for s in (150, 80, 38, 26, 20))
        self.fog = pygame.Surface((W, H), pygame.SRCALPHA)
        self.veil = pygame.Surface((W, H), pygame.SRCALPHA)
        self.veil.fill((6, 7, 11, 185))
        self._discs, self._glows = {}, {}
        self.bg, self.bg_seed = None, None

    # -- light textures (cached) ----------------------------------------
    @staticmethod
    def _q(radius):
        return max(8, int(round(radius / 8.0)) * 8)

    def disc(self, radius):
        """White disc whose alpha fades from solid (centre) to nothing (edge). Subtracted from the fog."""
        q = self._q(radius)
        s = self._discs.get(q)
        if s is None:
            pg = self.pg
            s = pg.Surface((2 * q, 2 * q), pg.SRCALPHA)
            for i in range(q, 0, -2):
                t = i / q
                pg.draw.circle(s, (255, 255, 255, int(255 * (1 - t * t))), (q, q), i)
            self._discs[q] = s
        return s, q

    def glow(self, radius, color):
        """Soft coloured light, added on top of the scene."""
        q = self._q(radius)
        s = self._glows.get((q, color))
        if s is None:
            pg = self.pg
            s = pg.Surface((2 * q, 2 * q))
            s.fill((0, 0, 0))
            for i in range(q, 0, -3):
                k = 0.5 * (1 - i / q) ** 2
                pg.draw.circle(s, (int(color[0] * k), int(color[1] * k), int(color[2] * k)), (q, q), i)
            self._glows[(q, color)] = s
        return s, q

    def text(self, font, s, color, pos, center=False):
        img = font.render(s, True, color)
        r = img.get_rect()
        if center:
            r.center = pos
        else:
            r.topleft = pos
        self.screen.blit(img, r)

    # -- static background ------------------------------------------------
    def build_bg(self, grid, seed):
        pg = self.pg
        s = pg.Surface((W, H))
        rng = Rng(int(seed) * 31 + 7)
        for r in range(ROWS):
            for c in range(COLS):
                x, y = c * CELL, r * CELL
                if grid[r][c]:
                    v = int(rng.rand() * 10)
                    pg.draw.rect(s, (WALL[0] + v, WALL[1] + v, WALL[2] + v), (x, y, CELL, CELL))
                    if r == 0 or not grid[r - 1][c]:
                        pg.draw.rect(s, WALL_TOP, (x, y, CELL, 3))
                else:
                    v = int(rng.rand() * 7)
                    pg.draw.rect(s, (FLOOR[0] + v, FLOOR[1] + v, FLOOR[2] + v), (x, y, CELL, CELL))
        for slot in range(MAX_PLAYERS):
            hx, hy = hearth_pos(slot)
            pg.draw.circle(s, tuple(int(v * 0.35) for v in COLORS[slot]), (int(hx), int(hy)), int(HEARTH_R), 2)
        self.bg, self.bg_seed = s, seed

    # -- sprites ---------------------------------------------------------
    def draw_player(self, x, y, p, slot, name, t, me=False):
        pg, scr = self.pg, self.screen
        col = COLORS[slot % MAX_PLAYERS]
        x, y = int(x), int(y)
        ghost = p["inv"] > 0 and int(t * 14) % 2 == 0
        if not ghost:
            pg.draw.circle(scr, col, (x, y), PLAYER_R)
            pg.draw.circle(scr, tuple(min(255, v + 70) for v in col), (x, y), PLAYER_R - 5)
        pg.draw.circle(scr, (12, 12, 18), (x, y), PLAYER_R, 2)
        if me:
            pg.draw.circle(scr, (255, 255, 255), (x, y), PLAYER_R + 4, 1)
        n = int(p["load"])
        for i in range(n):                 # your haul orbits you - everybody can count it
            a = t * 2.4 + i * math.tau / max(n, 1)
            pg.draw.circle(scr, (255, 205, 100), (int(x + math.cos(a) * (PLAYER_R + 8)),
                                                 int(y + math.sin(a) * (PLAYER_R + 8))), 3)
        if p["stun"] > 0:                  # dizzy sparks
            for i in range(3):
                a = t * 9 + i * 2.1
                pg.draw.circle(scr, (255, 255, 120), (int(x + math.cos(a) * 15), int(y - 17 + math.sin(a) * 4)), 2)
        self.text(self.f_tiny, name, (225, 228, 240), (x, y - PLAYER_R - 17), center=True)

    # -- scenes ----------------------------------------------------------
    def draw(self, view, my_id, particles, t, host_ip="", is_host=False, message="", banner=None):
        scr = self.screen
        if view.grid is not None and (self.bg is None or self.bg_seed != view.seed):
            self.build_bg(view.grid, view.seed)
        if self.bg is not None:
            scr.blit(self.bg, (0, 0))
        else:
            scr.fill(BG)
        if view.phase == "lobby":
            scr.blit(self.veil, (0, 0))
            self._lobby(view, my_id, host_ip, is_host, message)
            return
        self._world(view, my_id, particles, t)
        self._hud(view, my_id)
        if view.phase == "countdown":
            self.text(self.f_huge, str(max(1, int(math.ceil(view.timer)))), (255, 235, 200), (W // 2, H // 2), center=True)
            self.text(self.f_mid, "Grab embers. Carry them home. Don't get seen.", (200, 204, 220), (W // 2, H // 2 + 90), center=True)
        elif view.phase == "over":
            self._results(view)
        if view.me is not None and not view.me["active"] and view.phase != "lobby":
            self.text(self.f_mid, "Match in progress - you join the next one", (255, 220, 140), (W // 2, H - 60), center=True)
        if banner:
            self.text(self.f_mid, banner[0], (255, 214, 120), (W // 2, 78), center=True)

    def _world(self, view, my_id, particles, t):
        pg, scr = self.pg, self.screen
        lights = []                        # (x, y, radius, colour)
        for slot in {v["slot"] for v in view.roster.values()} or {0}:
            hx, hy = hearth_pos(slot)
            lights.append((hx, hy, 55, COLORS[slot]))
        banking = [o for o in view.others.values() if o["bank"]]
        for pid, o in view.others.items():
            d = view.disp.get(pid)
            if d:
                lights.append((d[0], d[1], light_of(o), COLORS[view.slot_of(pid)]))
                if o["bank"]:
                    lights.append((d[0], d[1], 150, COLORS[view.slot_of(pid)]))
        me = view.me
        if me is not None and me["active"] and view.me_disp:
            lights.append((view.me_disp[0], view.me_disp[1], light_of(me), COLORS[view.slot_of(my_id)]))
        for e in view.embers:
            lights.append((e["x"], e["y"], BRIGHT_GLOW if e["v"] > 1 else EMBER_GLOW + 14, EMBER_COL))
        for x, y, r, col in lights:        # warm colour on the scene
            s, q = self.glow(r, col)
            scr.blit(s, (int(x) - q, int(y) - q), special_flags=pg.BLEND_RGB_ADD)
        for slot in {v["slot"] for v in view.roster.values()} or {0}:   # hearth flames
            hx, hy = hearth_pos(slot)
            f = 6 + 2 * math.sin(t * 9 + slot)
            pg.draw.circle(scr, COLORS[slot], (int(hx), int(hy)), int(f))
            pg.draw.circle(scr, (255, 245, 210), (int(hx), int(hy)), int(f * 0.5))
        for e in view.embers:
            f = 1 + 0.25 * math.sin(t * 8 + e["id"])
            if e["v"] > 1:
                for k in range(2):
                    pg.draw.circle(scr, (255, 200, 90), (int(e["x"]), int(e["y"])), int((11 + 5 * k + 3 * math.sin(t * 5)) * f), 1)
                pg.draw.circle(scr, (255, 235, 170), (int(e["x"]), int(e["y"])), 7)
            else:
                pg.draw.circle(scr, EMBER_COL, (int(e["x"]), int(e["y"])), int(5 * f))
                pg.draw.circle(scr, (255, 235, 180), (int(e["x"]), int(e["y"])), 2)
        for pid, o in view.others.items():
            d = view.disp.get(pid)
            if d:
                self.draw_player(d[0], d[1], o, view.slot_of(pid), view.name_of(pid), t)
        if me is not None and me["active"] and view.me_disp:
            self.draw_player(view.me_disp[0], view.me_disp[1], me, view.slot_of(my_id), view.name_of(my_id), t, me=True)
        for q in particles.items:
            k = max(0.0, q[4] / q[5])
            col = tuple(int(v * k) for v in q[6])
            pg.draw.circle(scr, col, (int(q[0]), int(q[1])), q[7])
        self.fog.fill((0, 0, 0, FOG_ALPHA))      # the darkness, with holes cut by every light
        for x, y, r, _ in lights:
            s, q = self.disc(r)
            self.fog.blit(s, (int(x) - q, int(y) - q), special_flags=pg.BLEND_RGBA_SUB)
        scr.blit(self.fog, (0, 0))
        if banking:
            self.text(self.f_tiny, "someone is banking!", (255, 214, 120), (W // 2, CELL + 12), center=True)

    def _hud(self, view, my_id):
        pg, scr = self.pg, self.screen
        pg.draw.rect(scr, (14, 15, 22), (0, 0, W, CELL))
        x = 12
        for pid in sorted(view.roster):
            col = COLORS[view.slot_of(pid)]
            pg.draw.circle(scr, col, (x + 6, CELL // 2), 6)
            label = "%s %d" % (view.name_of(pid), view.scores.get(pid, 0))
            self.text(self.f_small, label, (240, 240, 248) if pid == my_id else (170, 174, 190), (x + 18, 12))
            x += 150
        secs = int(math.ceil(max(view.timer, 0)))
        clock = "%d:%02d" % (secs // 60, secs % 60) if view.phase == "play" else ("READY" if view.phase == "countdown" else "")
        self.text(self.f_mid, clock, (255, 235, 200), (690, CELL // 2), center=True)
        me = view.me
        if me is not None and me["active"]:
            self.text(self.f_small, "Carrying %d" % me["load"], (255, 205, 100), (770, 12))
            ready = 1 - min(1.0, me["dcd"] / DASH_CD)
            pg.draw.rect(scr, (46, 48, 62), (880, 14, 64, 12))
            pg.draw.rect(scr, (140, 230, 160) if ready >= 1 else (120, 124, 150), (880, 14, int(64 * ready), 12))

    def _results(self, view):
        pg, scr = self.pg, self.screen
        scr.blit(self.veil, (0, 0))
        winners, best = view.results()
        if not winners:
            head = "Nobody banked a thing!"
        elif len(winners) == 1:
            head = "%s wins!" % view.name_of(winners[0])
        else:
            head = "Draw: " + " & ".join(view.name_of(w) for w in winners)
        self.text(self.f_big, head, (255, 220, 120), (W // 2, 150), center=True)
        y = 240
        for pid in sorted(view.scores, key=lambda i: -view.scores[i]):
            pg.draw.circle(scr, COLORS[view.slot_of(pid)], (W // 2 - 140, y + 12), 9)
            self.text(self.f_mid, "%s   %d" % (view.name_of(pid), view.scores[pid]), (235, 236, 244), (W // 2 - 115, y))
            y += 46
        self.text(self.f_small, "Back to the lobby in %d..." % max(0, int(math.ceil(view.timer))), (150, 154, 170), (W // 2, H - 50), center=True)

    def _lobby(self, view, my_id, host_ip, is_host, message):
        pg, scr = self.pg, self.screen
        self.text(self.f_big, "GLOAM", (255, 190, 90), (W // 2, 100), center=True)
        self.text(self.f_small, "light, greed and nerve", (150, 154, 170), (W // 2, 150), center=True)
        y = 200
        for pid in sorted(view.roster):
            pg.draw.circle(scr, COLORS[view.slot_of(pid)], (W // 2 - 140, y + 14), 11)
            tag = "  (host)" if pid == HOST_ID else "  (you)" if pid == my_id else ""
            self.text(self.f_mid, view.name_of(pid) + tag, (235, 236, 244), (W // 2 - 115, y))
            y += 44
        if is_host:
            self.text(self.f_mid, "Others join with IP:  %s" % host_ip, (150, 200, 255), (W // 2, 420), center=True)
            if len(view.roster) >= 2:
                self.text(self.f_mid, "Press ENTER to start", (130, 235, 150), (W // 2, 470), center=True)
            else:
                self.text(self.f_mid, "Waiting for another player...", (170, 172, 184), (W // 2, 470), center=True)
        else:
            self.text(self.f_mid, "Waiting for the host to start...", (170, 172, 184), (W // 2, 450), center=True)
        self.text(self.f_tiny, "WASD / arrows move   -   SPACE dash   -   carry embers to your hearth   -   more embers = brighter = easier to spot",
                  (110, 114, 130), (W // 2, H - 30), center=True)
        note = message or view.note
        if note:
            self.text(self.f_small, note, (255, 130, 130), (W // 2, 530), center=True)

    def draw_menu(self, name, ip_text, focus, found, scanning, message, t):
        pg, scr = self.pg, self.screen
        scr.fill(BG)
        self.text(self.f_big, "GLOAM", (255, 190, 90), (W // 2, 90), center=True)
        self.text(self.f_small, "a LAN game of light, greed and nerve", (150, 154, 170), (W // 2, 140), center=True)
        cur = "_" if int(t * 2) % 2 == 0 else " "

        def field(label, value, y, active):
            self.text(self.f_small, label, (150, 154, 168), (W // 2, y - 20), center=True)
            box = pg.Rect(W // 2 - 170, y, 340, 46)
            pg.draw.rect(scr, (30, 32, 44), box, border_radius=6)
            pg.draw.rect(scr, (255, 190, 90) if active else (80, 86, 104), box, 2, border_radius=6)
            self.text(self.f_mid, value + (cur if active else ""), (235, 236, 244), (box.x + 14, box.y + 8))

        field("Your name", name, 220, focus == "name")
        self.text(self.f_mid, "[F1]  Host a game", (130, 235, 150), (W // 2, 305), center=True)
        field("or type the host's IP and press ENTER to join", ip_text, 365, focus == "ip")
        if found:
            self.text(self.f_small, "Found on your network (ENTER with an empty IP box joins the first):", (150, 200, 255), (W // 2, 445), center=True)
            for i, h in enumerate(found[:3]):
                self.text(self.f_small, "%s  -  %s  (%d/%d)" % (h["name"], h["ip"], h["players"], h["max_players"]),
                          (210, 212, 224), (W // 2, 473 + i * 26), center=True)
        else:
            lbl = "Searching the LAN...   (F5 to search again)" if scanning else "No games found. Type the host's IP.   (F5 to search again)"
            self.text(self.f_small, lbl, (130, 134, 148), (W // 2, 450), center=True)
        self.text(self.f_tiny, "TAB switches field", (110, 114, 128), (W - 100, H - 20), center=True)
        if message:
            self.text(self.f_small, message, (255, 130, 130), (W // 2, 565), center=True)


# ----------------------------------------------------------------------------
# main loop
# ----------------------------------------------------------------------------
def read_input(pg):
    k = pg.key.get_pressed()
    return {"dx": int(k[pg.K_RIGHT] or k[pg.K_d]) - int(k[pg.K_LEFT] or k[pg.K_a]),
            "dy": int(k[pg.K_DOWN] or k[pg.K_s]) - int(k[pg.K_UP] or k[pg.K_w]),
            "dash": bool(k[pg.K_SPACE] or k[pg.K_LSHIFT] or k[pg.K_RSHIFT])}


def run(args):
    import pygame
    from lanplay import Host, Client, Ticker, discover_async, get_local_ip

    pygame.init()
    pygame.display.set_caption("Gloam")
    screen = pygame.display.set_mode((W, H))
    clock = pygame.time.Clock()
    rend = Renderer(screen)

    name = (args.name or "Player")[:NAME_MAX]            # editable in the menu; cleaned when used
    focus = "ip" if (args.name or args.join) else "name"
    ip_text = args.join or ""
    state = "menu"                                        # menu | connecting | game
    game = None
    message = ""
    host_ip = ""
    scan = discover_async(GAME_ID)
    particles = Particles()
    banner = None                                         # [text, seconds_left]
    connect_started = 0.0

    def leave(msg=""):
        nonlocal state, game, message, scan, particles, banner
        if game is not None:
            game.close()
        state, game, message, banner = "menu", None, msg, None
        particles = Particles()
        scan = discover_async(GAME_ID)

    def start_host():
        nonlocal state, game, host_ip, message
        try:
            net = Host(GAME_ID, "%s's room" % clean_name(name), max_players=MAX_PLAYERS)
            net.start()
        except OSError as ex:
            message = "Can't host: %s" % ex
            return
        game, state, message = HostGame(net, clean_name(name), Ticker), "game", ""
        host_ip = get_local_ip()

    def start_join(ip, port=None):
        nonlocal state, game, message, connect_started
        c = Client(GAME_ID, clean_name(name))            # single-use: a new Client per attempt
        if port:
            c.connect_async(ip, port)
        else:
            c.connect_async(ip)
        game, state, message = ClientGame(c, Ticker), "connecting", ""
        connect_started = time.monotonic()

    if args.host:
        start_host()
    elif args.join:
        start_join(args.join)

    running = True
    while running:
        dt = clock.tick(60) / 1000.0
        now = time.monotonic()

        for e in pygame.event.get():
            if e.type == pygame.QUIT:
                running = False
            elif e.type != pygame.KEYDOWN:
                continue
            elif state == "menu":
                if e.key == pygame.K_ESCAPE:
                    running = False
                elif e.key == pygame.K_F1:
                    start_host()
                elif e.key == pygame.K_F5:
                    scan = discover_async(GAME_ID)
                elif e.key == pygame.K_TAB:
                    focus = "ip" if focus == "name" else "name"
                elif e.key == pygame.K_BACKSPACE:
                    if focus == "name":
                        name = name[:-1]
                    else:
                        ip_text = ip_text[:-1]
                elif e.key in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    if focus == "name":
                        focus = "ip"
                    elif ip_text.strip():
                        start_join(ip_text.strip())
                    elif scan and scan.results:
                        h = scan.results[0]
                        start_join(h["ip"], h.get("port"))
                    else:
                        message = "Type the host's IP address first (or F1 to host)."
                elif focus == "name":
                    if e.unicode and e.unicode.isprintable() and len(name) < NAME_MAX:
                        name += e.unicode
                elif e.unicode and e.unicode in "0123456789." and len(ip_text) < 15:
                    ip_text += e.unicode
            elif e.key == pygame.K_ESCAPE:
                leave()
            elif state == "game" and e.key in (pygame.K_RETURN, pygame.K_KP_ENTER) \
                    and isinstance(game, HostGame) and game.world.phase == "lobby":
                message = "" if game.start_match() else "Need at least 2 players."

        if state in ("connecting", "game") and game is not None:
            statuses = game.frame(dt, read_input(pygame) if state == "game" else NO_INPUT, now)
            for kind, data in statuses:
                if kind == "connected":
                    state = "game"
                elif kind == "failed":
                    leave("Connection failed: %s" % (data,))
                    break
                elif kind == "disconnected":
                    leave("Disconnected from the host.")
                    break
            if state == "connecting" and now - connect_started > 12:
                leave("Connection timed out.")

        if state == "game" and game is not None:
            for kind, x, y, arg in game.fx:
                if kind == "alert":
                    banner = ["A bright ember flares somewhere in the dark!", 3.0]
                particles.fx(kind, x, y, arg)
            game.fx = []
            for pid, o in game.view.others.items():      # dash trails
                if o["dash"] and pid in game.view.disp:
                    particles.burst(game.view.disp[pid][0], game.view.disp[pid][1], 1, 20, 0.3, COLORS[game.view.slot_of(pid)])
            me = game.view.me
            if me and me["active"] and game.view.me_disp and me["dcd"] > DASH_CD - DASH_TIME:
                particles.burst(game.view.me_disp[0], game.view.me_disp[1], 1, 20, 0.3, COLORS[game.view.slot_of(game.net.my_id)])
        particles.update(dt)
        if banner:
            banner[1] -= dt
            if banner[1] <= 0:
                banner = None

        t = now
        if state == "menu":
            found = list(scan.results) if scan else []
            rend.draw_menu(name, ip_text, focus, found, bool(scan and not scan.done), message, t)
        elif state == "connecting" or not game.view.have_state:
            screen.fill(BG)
            rend.text(rend.f_mid, "Connecting...   (ESC to cancel)", (200, 202, 212), (W // 2, H // 2), center=True)
        else:
            rend.draw(game.view, game.net.my_id, particles, t, host_ip, isinstance(game, HostGame), message, banner)
        pygame.display.flip()

    if game is not None:
        game.close()
    pygame.quit()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Gloam - LAN game of light, greed and nerve")
    ap.add_argument("--name", help="your display name")
    ap.add_argument("--host", action="store_true", help="start hosting immediately")
    ap.add_argument("--join", metavar="IP", help="join this host immediately")
    run(ap.parse_args())
