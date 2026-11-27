#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""坦克大战 · 局域网联机服务器

设计：服务端权威模拟（20 tick/s），客户端只上传按键、下载状态。
     单机 = 一个人连；联机 = 两个人进同一局，合作守基地。
     零依赖，只用 Python 标准库。

启动：/opt/homebrew/bin/python3.11 server.py
"""

import json
import os
import queue
import random
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

ROOT = os.path.dirname(os.path.abspath(__file__))
HTML_PATH = os.path.join(ROOT, "坦克动荡.html")
PORT = int(os.environ.get("TANK_PORT", "8790"))

CELL = 32
COLS = ROWS = 13
TANK = 26
TICK = 0.05                 # 20Hz 逻辑帧
PLAYER_SPEED = 2.6
ENEMY_SPEED = 1.9
BULLET_SPEED = 7.5
PLAYER_CD = 0.34            # 开火冷却（秒）
ENEMY_CD = 1.15
MAX_ENEMIES = 4
TOTAL_ENEMIES = 20
PLAYER_LIVES = 3
RESPAWN = 1.8
IDLE_EVICT = 25.0
STALE_JOIN = 12.0

# 地图：. 空  B 砖  S 钢  W 水  G 草  H 基地
MAP = [
    ".............",
    ".BB.BBB.BB...",
    ".B..B...B..B.",
    ".B..B.B.B..B.",
    ".BB.BBB.BB.B.",
    ".B.....S...B.",
    ".B..SS.SS..B.",
    ".B.....S...B.",
    ".BB.BBB.BB.B.",
    ".B..B.B.B..B.",
    ".B..B...B..B.",
    ".BB.BBB.BB...",
    ".....SHS.....",
]

DIRS = [(0, -1), (1, 0), (0, 1), (-1, 0)]
ENEMY_SPAWNS = [(0, 0), (6, 0), (12, 0)]
PLAYER_SPAWNS = [(3, 12), (9, 12)]


def cells_for(x, y, size):
    cy0 = int(y // CELL)
    cy1 = int((y + size - 1) // CELL)
    cx0 = int(x // CELL)
    cx1 = int((x + size - 1) // CELL)
    return [(cx, cy) for cy in range(cy0, cy1 + 1) for cx in range(cx0, cx1 + 1)]


class Tank:
    __slots__ = ("x", "y", "dir", "side", "slot", "cool", "alive", "lives",
                 "input", "guard", "ai_timer", "respawn_t")

    def __init__(self, gx, gy, side, slot=-1):
        self.x = gx * CELL + (CELL - TANK) / 2.0
        self.y = gy * CELL + (CELL - TANK) / 2.0
        self.dir = 0 if side != "e" else 2
        self.side = side
        self.slot = slot
        self.cool = 0.0
        self.alive = True
        self.lives = PLAYER_LIVES if side != "e" else 1
        self.input = {"u": False, "d": False, "l": False, "r": False, "f": False}
        self.guard = 1.2
        self.ai_timer = 0.0
        self.respawn_t = 0.0


class World:
    def __init__(self):
        self.players = {}
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.reset()

    def reset(self):
        """重置战场，但保留已加入的玩家（开局不清人）"""
        self.players = getattr(self, "players", {})
        self.bricks = set()
        self.steels = set()
        self.waters = set()
        self.grasses = set()
        self.base = (6, 12)
        self.base_alive = True
        for y, row in enumerate(MAP):
            for x, ch in enumerate(row):
                if ch == "B":
                    self.bricks.add((x, y))
                elif ch == "S":
                    self.steels.add((x, y))
                elif ch == "W":
                    self.waters.add((x, y))
                elif ch == "G":
                    self.grasses.add((x, y))
        now = time.time()
        self.players = {k: v for k, v in self.players.items()
                        if now - LAST_SEEN.get(k, 0) < IDLE_EVICT}
        for slot, t in self.players.items():
            sp = PLAYER_SPAWNS[slot]
            t.x = sp[0] * CELL + (CELL - TANK) / 2.0
            t.y = sp[1] * CELL + (CELL - TANK) / 2.0
            t.dir = 0
            t.alive = True
            t.lives = PLAYER_LIVES
            t.guard = 1.4
            t.cool = 0.0
            t.respawn_t = 0.0
            t.input = {"u": False, "d": False, "l": False, "r": False, "f": False}
        self.enemies = []
        self.bullets = []
        self.enemy_left = TOTAL_ENEMIES
        self.spawn_timer = 1.0
        self.status = "waiting"      # waiting / playing / win / lose
        self.tick = 0
        self.score = 0
        self.mapver = 0
        self.touched = time.time()

    # ---------------- 碰撞 ----------------
    def blocked(self, x, y, size, self_tank=None):
        if x < 0 or y < 0 or x + size > COLS * CELL or y + size > ROWS * CELL:
            return True
        for c in cells_for(x, y, size):
            if c in self.bricks or c in self.steels:
                return True
        others = list(self.players.values()) + self.enemies
        for t in others:
            if t is self_tank or not t.alive:
                continue
            if (x < t.x + TANK and x + size > t.x) and (y < t.y + TANK and y + size > t.y):
                return True
        return False

    def try_move(self, t, d, speed):
        dx, dy = DIRS[d]
        nx = t.x + dx * speed
        if not self.blocked(nx, t.y, TANK, t):
            t.x = nx
            return True
        ny = t.y + dy * speed
        if not self.blocked(t.x, ny, TANK, t):
            t.y = ny
            return True
        return False

    def fire(self, t):
        dx, dy = DIRS[t.dir]
        cx = t.x + TANK / 2.0 + dx * (TANK / 2.0 + 3)
        cy = t.y + TANK / 2.0 + dy * (TANK / 2.0 + 3)
        self.bullets.append({"x": cx, "y": cy, "dir": t.dir, "own": t.side})

    # ---------------- 敌人 ----------------
    def spawn_enemy(self):
        if self.enemy_left <= 0 or len(self.enemies) >= MAX_ENEMIES:
            return
        spots = list(ENEMY_SPAWNS)
        random.shuffle(spots)
        for gx, gy in spots:
            x = gx * CELL + (CELL - TANK) / 2.0
            y = gy * CELL + (CELL - TANK) / 2.0
            if any(abs(e.x - x) < TANK and abs(e.y - y) < TANK for e in self.enemies):
                continue
            e = Tank(gx, gy, "e")
            e.ai_timer = random.uniform(0.25, 1.1)
            self.enemies.append(e)
            self.enemy_left -= 1
            return

    # ---------------- 一帧 ----------------
    def step(self):
        dt = TICK

        # 玩家
        for t in self.players.values():
            if not t.alive:
                t.respawn_t -= dt
                if t.respawn_t <= 0 and t.lives > 0:
                    sp = PLAYER_SPAWNS[t.slot]
                    t.x = sp[0] * CELL + (CELL - TANK) / 2.0
                    t.y = sp[1] * CELL + (CELL - TANK) / 2.0
                    t.dir = 0
                    t.alive = True
                    t.guard = 1.4
                continue
            t.cool = max(0.0, t.cool - dt)
            t.guard = max(0.0, t.guard - dt)
            inp = t.input
            d = -1
            if inp["u"]:
                d = 0
            elif inp["r"]:
                d = 1
            elif inp["d"]:
                d = 2
            elif inp["l"]:
                d = 3
            if d >= 0:
                t.dir = d
                self.try_move(t, d, PLAYER_SPEED)
            if inp["f"] and t.cool <= 0:
                self.fire(t)
                t.cool = PLAYER_CD

        # 敌人
        for e in list(self.enemies):
            e.cool = max(0.0, e.cool - dt)
            e.guard = max(0.0, e.guard - dt)
            e.ai_timer -= dt
            if e.ai_timer <= 0:
                e.ai_timer = random.uniform(0.45, 1.5)
                tx, ty = self.base[0] * CELL, self.base[1] * CELL
                alive_p = [p for p in self.players.values() if p.alive]
                if alive_p and random.random() < 0.55:
                    p = min(alive_p, key=lambda q: abs(q.x - e.x) + abs(q.y - e.y))
                    tx, ty = p.x, p.y
                ddx, ddy = tx - e.x, ty - e.y
                if abs(ddx) > abs(ddy):
                    e.dir = 1 if ddx > 0 else 3
                else:
                    e.dir = 2 if ddy > 0 else 0
            if not self.try_move(e, e.dir, ENEMY_SPEED):
                e.dir = random.randint(0, 3)
            if e.cool <= 0 and random.random() < 0.32:
                self.fire(e)
                e.cool = ENEMY_CD

        # 子弹（分两小步推进，减少穿墙）
        for b in list(self.bullets):
            dx, dy = DIRS[b["dir"]]
            dead = False
            for _ in range(2):
                b["x"] += dx * BULLET_SPEED / 2.0
                b["y"] += dy * BULLET_SPEED / 2.0
                if not (0 <= b["x"] <= COLS * CELL and 0 <= b["y"] <= ROWS * CELL):
                    dead = True
                    break
                c = (int(b["x"] // CELL), int(b["y"] // CELL))
                if c in self.steels:
                    dead = True
                    break
                if c in self.bricks:
                    self.bricks.discard(c)
                    self.mapver += 1
                    dead = True
                    break
                if c == self.base and self.base_alive:
                    self.base_alive = False
                    self.status = "lose"
                    dead = True
                    break
                hit = None
                for t in list(self.enemies) + list(self.players.values()):
                    if not t.alive or t.guard > 0:
                        continue
                    if t.side == b["own"]:
                        continue
                    if t.x <= b["x"] <= t.x + TANK and t.y <= b["y"] <= t.y + TANK:
                        hit = t
                        break
                if hit is not None:
                    hit.alive = False
                    dead = True
                    if hit.side == "e":
                        self.score += 100
                    else:
                        hit.lives -= 1
                        hit.respawn_t = RESPAWN
                    break
            if dead:
                b["dead"] = True
        self.bullets = [b for b in self.bullets if not b.get("dead")]

        self.enemies = [e for e in self.enemies if e.alive]

        # 补敌人
        if self.status == "playing" and self.enemy_left > 0 and len(self.enemies) < MAX_ENEMIES:
            self.spawn_timer -= dt
            if self.spawn_timer <= 0:
                self.spawn_enemy()
                self.spawn_timer = 1.7

        # 胜负
        if self.status == "playing":
            if self.enemy_left <= 0 and not self.enemies:
                self.status = "win"
            elif self.players and all((not p.alive and p.lives <= 0) for p in self.players.values()):
                self.status = "lose"

    # ---------------- 快照 ----------------
    def snapshot(self, for_slot=-1):
        return {
            "t": self.tick,
            "status": self.status,
            "score": self.score,
            "left": self.enemy_left + len(self.enemies),
            "base": {"x": self.base[0], "y": self.base[1], "alive": self.base_alive},
            "mapver": self.mapver,
            "bricks": [list(c) for c in sorted(self.bricks)],
            "steels": [list(c) for c in sorted(self.steels)],
            "waters": [list(c) for c in sorted(self.waters)],
            "grasses": [list(c) for c in sorted(self.grasses)],
            "players": [
                {"slot": s, "x": round(t.x, 2), "y": round(t.y, 2), "dir": t.dir,
                 "alive": t.alive, "lives": max(0, t.lives), "guard": round(t.guard, 2)}
                for s, t in sorted(self.players.items())
            ],
            "enemies": [
                {"x": round(e.x, 2), "y": round(e.y, 2), "dir": e.dir, "guard": round(e.guard, 2)}
                for e in self.enemies
            ],
            "bullets": [
                {"x": round(b["x"], 2), "y": round(b["y"], 2), "own": b["own"]}
                for b in self.bullets
            ],
            "you": for_slot,
            "room": {"players": len(self.players)},
        }


# ======================================================================
TOKENS = {}          # token -> slot
LAST_SEEN = {}       # slot -> 时间
W = World()
RUN = True

# ---------------- 局域网对战：房间 + SSE 下行队列 ----------------
NET_LOCK = threading.RLock()
NET = {"host": None, "guest": None}     # token
NET_NAME = {0: "", 1: ""}               # slot -> 昵称
NET_TS = {0: 0.0, 1: 0.0}               # slot -> 加入时间
SSE = {0: None, 1: None}                # slot -> 下行队列（0=房主收输入，1=客机收状态）
_LAN_ADDRS = None


def lan_addrs():
    """本机局域网地址，房主界面要显示出来让对手照着输"""
    global _LAN_ADDRS
    if _LAN_ADDRS is not None:
        return _LAN_ADDRS
    out = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("223.5.5.5", 80))
            ip = s.getsockname()[0]
        finally:
            s.close()
        if ip and not ip.startswith("127."):
            out.append(ip)
    except Exception:
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if ip and not ip.startswith("127.") and ip not in out:
            out.append(ip)
    except Exception:
        pass
    if out:
        _LAN_ADDRS = out
    return out or ["127.0.0.1"]


def presence():
    """房间状态：谁在、叫什么、还有没有连着"""
    return {
        "t": "p",
        "pl": [
            {"n": NET_NAME[0], "on": bool(NET["host"]) and SSE.get(0) is not None},
            {"n": NET_NAME[1], "on": bool(NET["guest"]) and SSE.get(1) is not None},
        ],
        "addrs": lan_addrs(),
    }


def push_presence():
    p = presence()
    for slot in (0, 1):
        qq = SSE.get(slot)
        if qq is None:
            continue
        try:
            qq.put_nowait(p)
        except queue.Full:
            pass


def presence_loop():
    """定时广播在线状态，掉线/重连都能被对面看到"""
    while RUN:
        time.sleep(1.5)
        try:
            push_presence()
        except Exception:
            pass


def free_slot():
    now = time.time()
    for i in (0, 1):
        t = W.players.get(i)
        if t is None or now - LAST_SEEN.get(i, 0) > STALE_JOIN:
            return i
    return -1


def ticker():
    while RUN:
        t0 = time.time()
        try:
            with W.lock:
                if W.status == "playing":
                    W.tick += 1
                    W.step()
                W.cond.notify_all()
        except Exception:
            pass
        time.sleep(max(0.0, TICK - (time.time() - t0)))


def alive_evict():
    """清掉长时间不动的玩家，腾出位置"""
    while RUN:
        time.sleep(5)
        with W.lock:
            for slot in list(W.players.keys()):
                if time.time() - LAST_SEEN.get(slot, 0) > IDLE_EVICT:
                    del W.players[slot]
                    for k, v in list(TOKENS.items()):
                        if v == slot:
                            del TOKENS[k]
            W.cond.notify_all()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TankBattle/1.0"

    def log_message(self, fmt, *args):
        pass

    # 浏览器关页面 / 断 SSE 时别在日志里甩一堆 ConnectionReset 堆栈
    def handle_one_request(self):
        try:
            super().handle_one_request()
        except (ConnectionResetError, BrokenPipeError, OSError):
            self.close_connection = True

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _sse(self, slot):
        qq = queue.Queue(maxsize=400)
        with NET_LOCK:
            SSE[slot] = qq
        # 一连上就把房间状态推过去：谁在、叫什么
        push_presence()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()
            while RUN:
                try:
                    item = qq.get(timeout=15)
                    data = "data: " + json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n\n"
                    self.wfile.write(data.encode("utf-8"))
                    self.wfile.flush()
                except queue.Empty:
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
        except Exception:
            pass
        finally:
            with NET_LOCK:
                if SSE.get(slot) is qq:
                    SSE[slot] = None
            push_presence()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            with open(HTML_PATH, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
            return
        if p == "/api/health":
            self._send(200, {"ok": True, "tick": W.tick})
            return
        if p == "/api/stream":
            q = parse_qs(urlparse(self.path).query)
            try:
                slot = int((q.get("slot") or ["0"])[0])
            except ValueError:
                slot = 0
            if slot not in (0, 1):
                slot = 0
            self._sse(slot)
            return
        if p == "/api/state":
            q = parse_qs(urlparse(self.path).query)
            token = (q.get("token") or [""])[0]
            try:
                since = int((q.get("since") or ["-1"])[0])
            except ValueError:
                since = -1
            slot = TOKENS.get(token, -1)
            if slot >= 0:
                LAST_SEEN[slot] = time.time()
            end = time.time() + 1.0
            with W.cond:
                while W.tick <= since and time.time() < end:
                    W.cond.wait(0.05)
                snap = W.snapshot(slot)
            self._send(200, snap)
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        p = urlparse(self.path).path
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n) if n else b"{}"
        try:
            body = json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            body = {}

        if p == "/api/join":
            slot = free_slot()
            if slot < 0:
                self._send(409, {"error": "满员，等一会儿再进", "full": True})
                return
            token = os.urandom(8).hex()
            with W.lock:
                W.players[slot] = Tank(PLAYER_SPAWNS[slot][0], PLAYER_SPAWNS[slot][1], "p%d" % slot, slot)
                TOKENS[token] = slot
                LAST_SEEN[slot] = time.time()
                W.touched = time.time()
                W.cond.notify_all()
            self._send(200, {"token": token, "slot": slot})
            return

        if p == "/api/start":
            token = body.get("token", "")
            slot = TOKENS.get(token, -1)
            if slot < 0:
                self._send(403, {"error": "先加入"})
                return
            with W.lock:
                if W.status != "playing":
                    W.reset()
                    W.status = "playing"
                    W.tick += 1
                    W.cond.notify_all()
            self._send(200, {"ok": True})
            return

        if p == "/api/input":
            token = body.get("token", "")
            slot = TOKENS.get(token, -1)
            if slot < 0:
                self._send(403, {"error": "先加入"})
                return
            LAST_SEEN[slot] = time.time()
            with W.lock:
                t = W.players.get(slot)
                if t is not None:
                    t.input = {k: bool(body.get(k)) for k in ("u", "d", "l", "r", "f")}
            self._send(200, {"ok": True})
            return

        if p == "/api/net-join":
            name = str(body.get("name") or "").strip()
            name = "".join(ch for ch in name if ch.isprintable())[:16] or "无名车长"
            want = str(body.get("role") or "").strip()      # host / guest / 空=自动
            role = None
            tok = ""
            slot = -1
            err = None
            with NET_LOCK:
                # 上次有人关了页面没来得及退房：超时就腾位置
                now = time.time()
                for s, key in ((0, "host"), (1, "guest")):
                    if NET[key] is not None and SSE.get(s) is None and now - NET_TS[s] > 15:
                        NET[key] = None
                        NET_NAME[s] = ""

                # 角色必须由点哪个按钮决定，不能按"谁先到"瞎分
                if want == "host":
                    if NET["host"] is not None:
                        err = ("这台电脑上已经有人建了房。要么让对方点「局域网 · 加入」，要么等它退出", False)
                    else:
                        tok = os.urandom(8).hex()
                        NET["host"] = tok
                        role, slot = "host", 0
                elif want == "guest":
                    if NET["host"] is None:
                        err = ("还没人建房。先让对方那台点「局域网 · 建房」，再回来点加入", False)
                    elif NET["guest"] is not None:
                        err = ("房间里已经两个人了，等对方退出再进", True)
                    else:
                        tok = os.urandom(8).hex()
                        NET["guest"] = tok
                        role, slot = "guest", 1
                else:
                    if NET["host"] is None:
                        tok = os.urandom(8).hex()
                        NET["host"] = tok
                        role, slot = "host", 0
                    elif NET["guest"] is None:
                        tok = os.urandom(8).hex()
                        NET["guest"] = tok
                        role, slot = "guest", 1
                    else:
                        err = ("房间已满，等对方退出再试", True)

                if role is not None:
                    NET_NAME[slot] = name
                    NET_TS[slot] = time.time()
            if err is not None:
                self._send(409, {"error": err[0], "full": err[1]})
                return
            peer = NET_NAME[1 - slot]
            push_presence()
            self._send(200, {"token": tok, "role": role, "slot": slot,
                             "name": name, "peer": peer, "addrs": lan_addrs()})
            return

        if p == "/api/push":
            to = body.get("to", -1)
            payload = body.get("payload")
            ok = False
            if to in (0, 1) and payload is not None:
                qq = SSE.get(to)
                if qq is not None:
                    try:
                        qq.put_nowait(payload)
                        ok = True
                    except queue.Full:
                        pass
            self._send(200, {"ok": ok})
            return

        if p == "/api/net-leave":
            tok = body.get("token", "")
            with NET_LOCK:
                if NET["host"] == tok:
                    NET["host"] = None
                    NET_NAME[0] = ""
                elif NET["guest"] == tok:
                    NET["guest"] = None
                    NET_NAME[1] = ""
            push_presence()
            self._send(200, {"ok": True})
            return

        self._send(404, {"error": "not found"})


def main():
    global RUN
    th = threading.Thread(target=ticker, daemon=True)
    th.start()
    threading.Thread(target=alive_evict, daemon=True).start()
    threading.Thread(target=presence_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    srv.daemon_threads = True
    print("坦克大战 已启动 http://0.0.0.0:%d" % PORT, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        RUN = False
        srv.shutdown()


if __name__ == "__main__":
    main()
