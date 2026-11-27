"""v2.1: звонки в чатах с людьми. Сервер только передаёт offer/answer и будит собеседника;
проверяем, что всё доходит до нужной стороны, а посторонний ничего не видит и не может."""

import base64
import hashlib
import hmac
import json

from fastapi.testclient import TestClient

from app.main import Settings, create_app
from test_app import BASE, Device, Pusher, as_room, join, new_room, pair, store

SDP = "v=0\r\no=- 1 2 IN IP4 127.0.0.1\r\ns=-\r\n"


def setup_room(client, pc, phone):
    pair(pc, phone)
    rid, code = new_room(phone, title="Мама", owner_name="Роман")
    return rid, as_room(phone), join(client, code)


def room_ws(client, rid, dev):
    ws = client.websocket_connect(f"/ws?role=room&room={rid}", headers=dev.headers())
    return ws


def wait_for(ws, kind):
    while True:
        msg = ws.receive_json()
        if msg["type"] == kind:
            return msg


def test_call_answer_and_hang_up(client, pc, phone):
    rid, owner, guest = setup_room(client, pc, phone)
    with room_ws(client, rid, guest) as gws, room_ws(client, rid, owner) as ows:
        r = owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP, "video": True})
        assert r.status_code == 200, r.text
        call = r.json()["call"]
        assert call["incoming"] is False and call["video"] is True and call["name"] == "Мама"
        ring = wait_for(gws, "call_ring")["call"]
        assert ring["id"] == call["id"] and ring["incoming"] is True and ring["name"] == "Роман"
        assert ring["url"] == f"/room/{rid}"
        # открыл приложение по уведомлению — видит, кто звонит, и получает предложение
        assert [c["id"] for c in guest.get("/api/calls/pending").json()["calls"]] == [call["id"]]
        assert owner.get("/api/calls/pending").json()["calls"] == []  # себе не звонит
        assert guest.get(f"/api/calls/{call['id']}").json()["sdp"] == SDP
        assert "sdp" not in owner.get(f"/api/calls/{call['id']}").json()
        # звонящий не может «ответить» сам себе
        assert owner.post(f"/api/calls/{call['id']}/answer", json={"sdp": SDP}).status_code == 403
        answer = SDP + "a=answer\r\n"
        assert guest.post(f"/api/calls/{call['id']}/answer", json={"sdp": answer}).status_code == 200
        assert wait_for(ows, "call_answer")["sdp"] == answer
        assert wait_for(gws, "call_taken")["id"] == call["id"]  # на других устройствах перестаёт звонить
        # второй раз ответить нельзя (например, со второго телефона)
        assert guest.post(f"/api/calls/{call['id']}/answer", json={"sdp": answer}).status_code == 409
        assert guest.post(f"/api/calls/{call['id']}/end", json={"reason": "hangup"}).status_code == 200
        end = wait_for(ows, "call_end")
        assert (end["reason"], end["by"]) == ("hangup", "guest")
    assert store(client).calls == {}


def test_strangers_cannot_see_or_join_a_call(client, pc, phone):
    rid, owner, guest = setup_room(client, pc, phone)
    cid = owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP}).json()["call"]["id"]
    stranger = Device(client, "room")
    assert stranger.get(f"/api/calls/{cid}").status_code == 404
    assert stranger.post(f"/api/calls/{cid}/answer", json={"sdp": SDP}).status_code == 404
    assert stranger.post(f"/api/calls/{cid}/end", json={}).status_code == 404
    assert stranger.post("/api/calls", json={"chat_id": rid, "sdp": SDP}).status_code == 404
    assert stranger.get("/api/calls/pending").json()["calls"] == []
    # без заголовка роли (запрос с чужого сайта) — отказ
    assert client.post("/api/calls", json={"chat_id": rid, "sdp": SDP}, headers={"Origin": "https://evil.example"}).status_code in (400, 403)


def test_call_needs_joined_guest_and_one_call_at_a_time(client, pc, phone):
    pair(pc, phone)
    rid, _ = new_room(phone)
    owner = as_room(phone)
    r = owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP})
    assert r.status_code == 409 and "ещё не вошёл" in r.json()["detail"]
    rid2, code2 = new_room(phone, title="Жена")
    owner2, guest = as_room(phone), join(client, code2)
    assert owner2.post("/api/calls", json={"chat_id": rid2, "sdp": SDP}).status_code == 200
    assert guest.post("/api/calls", json={"chat_id": rid2, "sdp": SDP}).status_code == 409
    assert owner2.post("/api/calls", json={"chat_id": rid2, "sdp": "<script>"}).status_code == 400
    assert owner2.post("/api/calls", json={"chat_id": rid2, "sdp": "v=0" + "x" * 70000}).status_code == 400


def test_incoming_and_missed_call_push(client, pc, phone):
    rid, owner, guest = setup_room(client, pc, phone)
    sub = {"endpoint": "https://push.example/mama", "keys": {"p256dh": "a" * 87, "auth": "b" * 22}}
    assert guest.post("/api/push/subscribe", json=sub).status_code == 200
    cid = owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP}).json()["call"]["id"]
    # передумал и сбросил, пока звонило → у мамы «пропущенный»
    assert owner.post(f"/api/calls/{cid}/end", json={"reason": "hangup"}).status_code == 200
    client.portal.call(store(client).flush_push)
    sent = [json.loads(d) for e, d in client.pusher.sent if e == sub["endpoint"]]
    assert [p["title"] for p in sent] == ["📞 Входящий звонок", "📞 Пропущенный звонок"]
    assert all(p["tag"] == f"call-{cid}" and p["body"] == "Роман" and p["url"] == f"/room/{rid}" for p in sent)
    assert [p["ring"] for p in sent] == [True, False]
    assert client.pusher.ttls[-2:] == [60, 86400]  # входящий живёт минуту, «пропущенный» — сутки


def test_nobody_answers_phone_rings_again_then_missed(tmp_path):
    """Пока не ответили — push повторяется (спящий телефон звенит снова), потом «пропущенный»."""
    settings = Settings(data_dir=tmp_path, public_url=BASE, call_ring_sec=0.35, call_rering_sec=0.1,
                        min_free_disk_mb=0, devices_per_ip=1000, cleanup_interval_sec=3600)
    with TestClient(create_app(settings), base_url=BASE) as c:
        pusher = c.app.state.store.push_sender = Pusher()
        pc, phone = Device(c, "pc"), Device(c, "phone")
        rid, owner, guest = setup_room(c, pc, phone)
        sub = {"endpoint": "https://push.example/g", "keys": {"p256dh": "a" * 87, "auth": "b" * 22}}
        guest.post("/api/push/subscribe", json=sub)
        with room_ws(c, rid, owner) as ows:
            owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP})
            assert wait_for(ows, "call_end")["reason"] == "missed"
        c.portal.call(c.app.state.store.flush_push)
        titles = [json.loads(d)["title"] for e, d in pusher.sent if e == sub["endpoint"]]
        assert titles == ["📞 Входящий звонок"] * 4 + ["📞 Пропущенный звонок"]
        assert c.app.state.store.calls == {}


def test_turn_keys_only_for_our_people(tmp_path, client, pc, phone):
    rid, owner, guest = setup_room(client, pc, phone)
    assert guest.get("/api/calls/ice").json() == {"ice_servers": []}  # TURN не настроен
    assert Device(client, "room").get("/api/calls/ice").status_code == 401
    settings = Settings(data_dir=tmp_path / "t", public_url="https://drop.example.com", turn_secret="s3cret",
                        min_free_disk_mb=0)
    with TestClient(create_app(settings), base_url="https://drop.example.com") as c:
        pc2, phone2 = Device(c, "pc"), Device(c, "phone")
        pc2.headers = lambda extra=None, d=pc2: {**Device.headers(d, extra), "Origin": "https://drop.example.com"}
        phone2.headers = lambda extra=None, d=phone2: {**Device.headers(d, extra), "Origin": "https://drop.example.com"}
        pair(pc2, phone2)
        servers = phone2.get("/api/calls/ice", headers={"X-PD-Role": "phone"}).json()["ice_servers"]
        assert servers[0]["urls"] == ["stun:drop.example.com:3478"]
        turn = servers[1]
        assert "turn:drop.example.com:3478?transport=udp" in turn["urls"]
        expected = base64.b64encode(hmac.new(b"s3cret", turn["username"].encode(), hashlib.sha1).digest()).decode()
        assert turn["credential"] == expected  # coturn проверит этот же HMAC
        assert ":" in turn["username"] and "acc:" not in turn["username"]  # id аккаунта не раскрываем


def test_call_ring_log_and_report(client, pc, phone, capsys):
    """v2.6: для починки звонков сервер пишет в журнал, достучался ли он до собеседника,
    и короткий отчёт телефона о соединении — без IP, имён и содержимого."""
    rid, owner, guest = setup_room(client, pc, phone)
    sub = {"endpoint": "https://push.example/mama", "keys": {"p256dh": "a" * 87, "auth": "b" * 22}}
    assert guest.post("/api/push/subscribe", json=sub).status_code == 200
    with room_ws(client, rid, guest) as gws:
        assert owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP, "video": False}).status_code == 200
        wait_for(gws, "call_ring")
    assert "call ring: video=0 callee=guest push=1 online=1" in capsys.readouterr().out
    report = {"chat_id": rid, "stage": "connected", "role": "callee", "device": "android", "turn": "yes",
              "state": "connected", "ice": "completed", "path_local": "relay", "path_remote": "srflx",
              "proto": "udp", "relay_proto": "tcp", "sound": "ok", "gather_ms": 812, "secs": 5, "rtt_ms": 61,
              "audio_in": 40000, "audio_out": 39000, "local_relay": 2, "remote_host": 3}
    assert guest.post("/api/calls/report", json=report).status_code == 200
    line = capsys.readouterr().out
    assert "call report: stage=connected role=callee device=android turn=yes" in line
    assert "path_local=relay path_remote=srflx proto=udp relay_proto=tcp" in line and "audio_in=40000" in line
    # чужие слова, IP и мусор в журнал не попадают
    bad = dict(report, device="1.2.3.4 <script>", proto="udp\ncall report: fake", audio_in="10.0.0.1", secs=True)
    assert guest.post("/api/calls/report", json=bad).status_code == 200
    line = capsys.readouterr().out
    assert "device=- " in line and "proto=- " in line and "audio_in=- " in line and "secs=- " in line
    assert "1.2.3.4" not in line and "<script>" not in line and line.count("call report:") == 1
    # посторонний отчёт прислать не может
    assert Device(client, "room").post("/api/calls/report", json=report).status_code == 404
    assert guest.post("/api/calls/report", json={"stage": "failed"}).status_code == 404


def test_push_error_is_logged_with_status_and_host(client, pc, phone, capsys):
    rid, owner, guest = setup_room(client, pc, phone)
    sub = {"endpoint": "https://push.example/mama?secret=1", "keys": {"p256dh": "a" * 87, "auth": "b" * 22}}
    assert guest.post("/api/push/subscribe", json=sub).status_code == 200

    class Rejected(Exception):
        response = type("R", (), {"status_code": 403})()

    def fail(info, data, ttl=None):
        raise Rejected()

    store(client).push_sender = fail
    owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP})
    client.portal.call(store(client).flush_push)
    out = capsys.readouterr().out
    assert "push error: Rejected 403 push.example" in out and "secret" not in out


def test_guest_with_own_account_gets_calls_on_account(client, pc, phone):
    """v2.6: жена со СВОИМ аккаунтом вошла по коду в чат мужа. Её iPhone подписан на push как аккаунт —
    звонок и сообщения этого чата должны приходить и туда, и в открытый список чатов (WebSocket)."""
    pair(pc, phone)
    rid, code = new_room(phone, title="Ира", owner_name="Роман")
    owner = as_room(phone)
    ira_pc, ira = Device(client, "pc"), Device(client, "phone")
    pair(ira_pc, ira)
    ira_room = as_room(ira)                       # тот же iPhone, страница чата
    assert ira_room.post("/api/get/code", json={"code": code}).status_code == 200
    ira.cookies = ira_room.cookies
    sub = {"endpoint": "https://push.example/ira", "keys": {"p256dh": "a" * 87, "auth": "b" * 22}}
    assert ira.post("/api/push/subscribe", json=sub).status_code == 200   # приложение на экране «Домой»
    titles = [r["title"] for r in ira.get("/api/rooms").json()["rooms"]]
    assert "Роман" in titles
    with ira.ws() as iws:
        cid = owner.post("/api/calls", json={"chat_id": rid, "sdp": SDP}).json()["call"]["id"]
        ring = wait_for(iws, "call_ring")["call"]   # открыт список чатов — появляется экран звонка
        assert ring["id"] == cid and ring["incoming"] is True and ring["url"] == f"/room/{rid}"
        assert owner.post(f"/api/calls/{cid}/end", json={"reason": "hangup"}).status_code == 200
        assert wait_for(iws, "call_end")["reason"] == "cancel"
    client.portal.call(store(client).flush_push)
    sent = [json.loads(d)["title"] for e, d in client.pusher.sent if e == sub["endpoint"]]
    assert sent == ["📞 Входящий звонок", "📞 Пропущенный звонок"]
    # обычное сообщение мужа тоже приходит уведомлением
    client.pusher.sent.clear()
    assert owner.post(f"/api/rooms/{rid}/messages", json={"text": "Привет"}).status_code == 200
    client.portal.call(store(client).flush_push)
    assert any(e == sub["endpoint"] for e, _ in client.pusher.sent)


def test_guest_link_needs_both_keys_in_one_browser(client, pc, phone):
    """Чужой аккаунт не может «привязать» себе чужой чат: нужен ключ собеседника этого чата."""
    pair(pc, phone)
    rid, code = new_room(phone)
    guest = join(client, code)
    other_pc, other = Device(client, "pc"), Device(client, "phone")
    pair(other_pc, other)
    sub = {"endpoint": "https://push.example/other", "keys": {"p256dh": "a" * 87, "auth": "b" * 22}}
    assert other.post("/api/push/subscribe", json=sub).status_code == 200
    other.get("/api/rooms")
    assert store(client).q("SELECT * FROM guest_links") == []
    as_room(phone).post("/api/calls", json={"chat_id": rid, "sdp": SDP})
    client.portal.call(store(client).flush_push)
    assert not [e for e, _ in client.pusher.sent if e == sub["endpoint"]]
    assert guest  # собеседник остался собой
