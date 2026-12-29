import copy
import json
import random
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

app = FastAPI()
app.mount("/static", StaticFiles(directory="static"), name="static")

COLORS = ["red", "yellow", "green", "blue"]
ACTIONS = ["skip", "reverse", "draw2"]
MAX_HISTORY = 15


def make_deck() -> List[Dict[str, str]]:
    deck: List[Dict[str, str]] = []
    for c in COLORS:
        deck.append({"color": c, "value": "0"})
        for n in range(1, 10):
            card = {"color": c, "value": str(n)}
            deck.extend([dict(card), dict(card)])
        for a in ACTIONS:
            card = {"color": c, "value": a}
            deck.extend([dict(card), dict(card)])
    for _ in range(4):
        deck.append({"color": "wild", "value": "wild"})
        deck.append({"color": "wild", "value": "wild4"})
    random.shuffle(deck)
    return deck


def ensure_deck(room: Dict[str, Any], needed: int = 1) -> None:
    while len(room["deck"]) < needed and len(room["discard"]) > 1:
        top = room["discard"][-1]
        pool = room["discard"][:-1]
        random.shuffle(pool)
        room["deck"].extend(pool)
        room["discard"] = [top]


def draw_cards(room: Dict[str, Any], count: int) -> List[Dict[str, str]]:
    drawn: List[Dict[str, str]] = []
    for _ in range(count):
        ensure_deck(room, 1)
        if not room["deck"]:
            break
        drawn.append(room["deck"].pop())
    return drawn


def can_play(card: Dict[str, str], top: Optional[Dict[str, str]], active_color: Optional[str]) -> bool:
    if not top:
        return True
    if card["color"] == "wild":
        return True
    color_ref = active_color or top["color"]
    return card["color"] == color_ref or card["value"] == top["value"]


def save_snapshot(room: Dict[str, Any]) -> None:
    snap = {
        "deck": copy.deepcopy(room["deck"]),
        "discard": copy.deepcopy(room["discard"]),
        "turn": room["turn"],
        "direction": room["direction"],
        "active_color": room["active_color"],
        "winner": room["winner"],
        "drawn_this_turn": room["drawn_this_turn"],
        "last_action": room["last_action"],
        "uno_vulnerable": room["uno_vulnerable"],
        "uno_called_by": list(room["uno_called_by"]),
        "hands": {p["uid"]: copy.deepcopy(p["hand"]) for p in room["players"]},
    }
    room["history"].append(snap)
    if len(room["history"]) > MAX_HISTORY:
        room["history"].pop(0)


def restore_snapshot(room: Dict[str, Any]) -> bool:
    if not room["history"]:
        return False
    snap = room["history"].pop()
    room["deck"] = snap["deck"]
    room["discard"] = snap["discard"]
    room["turn"] = snap["turn"]
    room["direction"] = snap["direction"]
    room["active_color"] = snap["active_color"]
    room["winner"] = snap["winner"]
    room["drawn_this_turn"] = snap["drawn_this_turn"]
    room["uno_vulnerable"] = snap["uno_vulnerable"]
    room["uno_called_by"] = snap["uno_called_by"]
    for p in room["players"]:
        if p["uid"] in snap["hands"]:
            p["hand"] = snap["hands"][p["uid"]]
    room["last_action"] = "पिछली चाल Undo कर दी गई"
    return True


def setup_round(room: Dict[str, Any]) -> None:
    room["deck"] = make_deck()
    room["discard"] = []
    room["direction"] = 1
    room["turn"] = 0
    room["winner"] = None
    room["drawn_this_turn"] = False
    room["uno_vulnerable"] = None
    room["uno_called_by"] = []
    room["history"] = []
    room["last_action"] = "नया गेम शुरू हुआ"

    for p in room["players"]:
        p["hand"] = draw_cards(room, 7)

    first = room["deck"].pop()
    while first["value"] == "wild4" and room["deck"]:
        room["deck"].insert(0, first)
        first = room["deck"].pop()

    room["discard"] = [first]
    room["active_color"] = None if first["color"] == "wild" else first["color"]

    n = len(room["players"])
    if n > 0:
        if first["value"] == "skip":
            room["turn"] = room["direction"] % n
        elif first["value"] == "reverse":
            room["direction"] *= -1
            if n == 2:
                room["turn"] = 1
        elif first["value"] == "draw2":
            target = room["players"][room["direction"] % n]
            target["hand"].extend(draw_cards(room, 2))
            room["turn"] = (2 * room["direction"]) % n


rooms: Dict[str, Dict[str, Any]] = {}


@app.get("/")
def home():
    with open("template/index.html", "r", encoding="utf-8") as f:
        return HTMLResponse(f.read())


async def send_error(ws: WebSocket, message: str) -> None:
    await ws.send_text(json.dumps({"type": "error", "message": message}))


async def broadcast(room: Dict[str, Any], alert: Optional[Dict[str, Any]] = None) -> None:
    players = room["players"]
    n = len(players)
    turn_idx = room["turn"] % n if n else 0
    turn_player = players[turn_idx] if n else None
    turn_name = turn_player["name"] if turn_player else ""
    top = room["discard"][-1] if room["discard"] else None
    started = bool(room["discard"]) and n >= 2

    vuln_player = next((p for p in players if p["uid"] == room["uno_vulnerable"]), None)

    players_summary = [
        {
            "uid": p["uid"],
            "name": p["name"],
            "count": len(p["hand"]),
            "uno": len(p["hand"]) == 1,
        }
        for p in players
    ]

    for i, p in enumerate(players):
        is_turn = started and (room["winner"] is None) and (i == turn_idx)
        hand_view = [
            {
                "color": c["color"],
                "value": c["value"],
                "playable": is_turn and can_play(c, top, room["active_color"]),
            }
            for c in p["hand"]
        ]
        payload = {
            "type": "state",
            "my_uid": p["uid"],
            "started": started,
            "players": players_summary,
            "hand": hand_view,
            "top": top,
            "active_color": room["active_color"],
            "direction": room["direction"],
            "turn": turn_name,
            "drawn_this_turn": is_turn and room["drawn_this_turn"],
            "winner": room["winner"],
            "last_action": room["last_action"],
            "deck_count": len(room["deck"]),
            "can_undo": len(room["history"]) > 0,
            "uno_active": vuln_player is not None,
            "uno_target": vuln_player["name"] if vuln_player else None,
            "uno_target_uid": vuln_player["uid"] if vuln_player else None,
            "alert": alert,
        }
        await p["ws"].send_text(json.dumps(payload))


@app.websocket("/ws/{room_id}/{name}")
async def ws_room(websocket: WebSocket, room_id: str, name: str):
    await websocket.accept()
    clean_name = (name or "Player").strip().replace(" ", "_")[:20]
    uid = f"{clean_name}_{random.randint(1000, 9999)}"

    room = rooms.setdefault(
        room_id,
        {
            "players": [],
            "deck": [],
            "discard": [],
            "turn": 0,
            "direction": 1,
            "active_color": None,
            "winner": None,
            "drawn_this_turn": False,
            "uno_vulnerable": None,
            "uno_called_by": [],
            "history": [],
            "last_action": "प्लेयर का इंतज़ार...",
        },
    )

    player = {"uid": uid, "name": clean_name, "hand": [], "ws": websocket}
    room["players"].append(player)

    if len(room["players"]) >= 2 and not room["discard"]:
        setup_round(room)
    elif len(room["players"]) >= 2 and room["discard"]:
        player["hand"] = draw_cards(room, 7)
        room["last_action"] = f"{clean_name} गेम में जुड़ा"
    else:
        room["last_action"] = f"{clean_name} जुड़ा—दूसरे प्लेयर का इंतज़ार"

    await broadcast(room)

    try:
        while True:
            raw = await websocket.receive_text()
            msg = json.loads(raw)
            msg_type = msg.get("type")

            players = room["players"]
            n = len(players)

            if msg_type == "restart":
                if n < 2:
                    await send_error(websocket, "कम से कम 2 प्लेयर ज़रूरी हैं।")
                    continue
                setup_round(room)
                await broadcast(room, {"kind": "info", "text": "गेम दोबारा शुरू हो गया!"})
                continue

            if msg_type == "undo":
                if restore_snapshot(room):
                    await broadcast(room, {"kind": "info", "text": f"{clean_name} ने पिछली चाल Undo की।"})
                else:
                    await send_error(websocket, "Undo करने के लिए कोई पिछली चाल नहीं है।")
                continue

            if msg_type == "uno_call":
                vuln_uid = room["uno_vulnerable"]
                if not vuln_uid:
                    await send_error(websocket, "अभी कोई UNO अलर्ट एक्टिव नहीं है।")
                    continue
                vuln_player = next((p for p in players if p["uid"] == vuln_uid), None)
                if not vuln_player:
                    room["uno_vulnerable"] = None
                    await broadcast(room)
                    continue

                if uid == vuln_uid:
                    if uid not in room["uno_called_by"]:
                        room["uno_called_by"].append(uid)
                    room["uno_vulnerable"] = None
                    room["last_action"] = f"{clean_name} ने खुद UNO! दबाया (सुरक्षित)"
                    await broadcast(room, {"kind": "safe", "text": f"{clean_name} ने UNO! कॉल कर लिया।"})
                    continue

                save_snapshot(room)
                penalty = draw_cards(room, 2)
                vuln_player["hand"].extend(penalty)
                room["uno_vulnerable"] = None
                room["uno_called_by"] = []
                room["last_action"] = f"{clean_name} ने पहले UNO! पकड़ा — {vuln_player['name']} को +2 पेनल्टी!"
                await broadcast(
                    room,
                    {
                        "kind": "penalty",
                        "text": f"UNO! पेनल्टी: {clean_name} ने पहले दबाया, {vuln_player['name']} को +2 कार्ड मिले!",
                    },
                )
                continue

            if n < 2 or not room["discard"]:
                await send_error(websocket, "कम से कम 2 प्लेयर ज़रूरी हैं।")
                continue

            if room["winner"] is not None:
                await send_error(websocket, f"गेम खत्म हो चुका है। विजेता: {room['winner']} — Restart दबाएँ।")
                continue

            room["turn"] %= n
            current_player = players[room["turn"]]
            if current_player["ws"] != websocket:
                await send_error(websocket, f"अभी {current_player['name']} की बारी है।")
                continue

            if msg_type == "play":
                idx = msg.get("index", -1)
                if not isinstance(idx, int) or idx < 0 or idx >= len(player["hand"]):
                    await send_error(websocket, "अमान्य कार्ड चुना गया।")
                    continue

                card = player["hand"][idx]
                top = room["discard"][-1]
                if not can_play(card, top, room["active_color"]):
                    await send_error(websocket, "यह कार्ड ऊपर वाले कार्ड से मैच नहीं करता।")
                    continue

                save_snapshot(room)

                # यदि पिछले 1-कार्ड वाले प्लेयर की बारी आ गई और उसने चाल चल दी, तो बिना पेनल्टी क्लियर
                if room["uno_vulnerable"] == uid:
                    room["uno_vulnerable"] = None

                chosen_color = msg.get("chosen_color")
                if card["color"] == "wild":
                    room["active_color"] = chosen_color if chosen_color in COLORS else "red"
                else:
                    room["active_color"] = card["color"]

                player["hand"].pop(idx)
                room["discard"].append(card)
                room["drawn_this_turn"] = False

                if len(player["hand"]) == 0:
                    room["winner"] = player["name"]
                    room["uno_vulnerable"] = None
                    room["last_action"] = f"{player['name']} जीत गया!"
                    await broadcast(room, {"kind": "win", "text": f"विजेता: {player['name']}! वापस गेम चालू करें।"})
                    continue

                step = 1
                val = card["value"]
                action_text = f"{player['name']} ने {card['color']} {val} खेला"

                if val == "reverse":
                    room["direction"] *= -1
                    action_text = f"{player['name']} ने दिशा पलट दी"
                    if n == 2:
                        step = 2
                elif val == "skip":
                    step = 2
                    skipped = players[(room["turn"] + room["direction"]) % n]["name"]
                    action_text = f"{player['name']} ने {skipped} की बारी स्किप की"
                elif val == "draw2":
                    target = players[(room["turn"] + room["direction"]) % n]
                    target["hand"].extend(draw_cards(room, 2))
                    step = 2
                    action_text = f"{player['name']} ने {target['name']} को +2 कार्ड दिए"
                elif val == "wild":
                    action_text = f"{player['name']} ने रंग {room['active_color']} चुना"
                elif val == "wild4":
                    target = players[(room["turn"] + room["direction"]) % n]
                    target["hand"].extend(draw_cards(room, 4))
                    step = 2
                    action_text = f"{player['name']} ने {target['name']} को +4 दिए और रंग {room['active_color']} चुना"

                alert = None
                if len(player["hand"]) == 1:
                    room["uno_vulnerable"] = uid
                    room["uno_called_by"] = []
                    action_text += " — 1 कार्ड बचा! UNO! दबाओ"
                    alert = {
                        "kind": "uno",
                        "text": f"{player['name']} के पास 1 कार्ड बचा है! UNO! बटन दबाओ (पहले दबाया तो पेनल्टी)!",
                    }

                room["last_action"] = action_text
                room["turn"] = (room["turn"] + step * room["direction"]) % n
                await broadcast(room, alert)

            elif msg_type == "draw":
                if room["drawn_this_turn"]:
                    await send_error(websocket, "इस बारी में पहले ही कार्ड खींच चुके हैं। खेलें या PASS दबाएँ।")
                    continue
                save_snapshot(room)
                drawn = draw_cards(room, 1)
                if drawn:
                    player["hand"].extend(drawn)
                room["drawn_this_turn"] = True
                room["last_action"] = f"{player['name']} ने 1 कार्ड खींचा"
                await broadcast(room)

            elif msg_type == "pass":
                if not room["drawn_this_turn"]:
                    await send_error(websocket, "पास करने से पहले 1 कार्ड खींचना ज़रूरी है।")
                    continue
                save_snapshot(room)
                room["drawn_this_turn"] = False
                room["last_action"] = f"{player['name']} ने बारी पास की"
                room["turn"] = (room["turn"] + room["direction"]) % n
                await broadcast(room)

            else:
                await send_error(websocket, "अज्ञात एक्शन।")

    except WebSocketDisconnect:
        old_turn_uid = room["players"][room["turn"]]["uid"] if room["players"] else None
        room["players"] = [x for x in room["players"] if x["ws"] != websocket]
        if room["players"]:
            room["turn"] %= len(room["players"])
            if old_turn_uid == uid:
                room["drawn_this_turn"] = False
            if room["uno_vulnerable"] == uid:
                room["uno_vulnerable"] = None
            room["last_action"] = f"{clean_name} डिस्कनेक्ट हो गया"
            await broadcast(room)
        else:
            rooms.pop(room_id, None)