import asyncio
from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient

from app import server
from app.engine import PokerEngine
from tests.test_engine import game_with_players
from tests.test_rules import cards
from tests.test_server import clean_table, _seat_two_bots_and_deal


def test_lobby_changes_do_not_add_fields_to_client_payloads():
    expected = {
        "phase", "pot", "community_cards", "players", "current_turn", "dealer",
        "small_blind_player", "big_blind_player", "hand_number", "last_action",
        "small_blind", "big_blind", "current_bet", "minimum_raise",
        "starting_stack", "max_hands", "hands_completed", "match_complete",
    }
    game = game_with_players()
    assert set(game.snapshot()) == expected
    assert set(game.snapshot("p1")) == expected
    game.start_hand()
    assert set(game.place_action("p1", "call")["state"]) == expected
    with TestClient(server.app) as client:
        with client.websocket_connect("/ws") as bot:
            bot.send_json({"type": "join", "player_id": "bot", "name": "Bot"})
            assert set(bot.receive_json()["payload"]) == expected | {"can_start", "running", "paused", "speed"}


@pytest.mark.parametrize("limit", [2, 6, 20])
def test_capacity_is_configurable_and_lobby_disconnect_frees_seat(limit):
    game = PokerEngine(max_players=limit)
    for i in range(limit):
        game.add_player(str(i), str(i))
    assert len(game.players) == game.max_players
    with pytest.raises(ValueError, match="Table is full"):
        game.add_player("extra", "Extra")
    game.remove_player("0")
    assert "0" not in game.players and "0" not in game.player_order
    assert len(game.players) < game.max_players
    game.add_player("extra", "Extra")
    assert len(game.players) == limit


@pytest.mark.parametrize("limit", [0, 1, 21, True, 2.5, "6"])
def test_engine_rejects_invalid_capacity(limit):
    with pytest.raises(ValueError, match="max_players"):
        PokerEngine(max_players=limit)


def test_joining_stays_closed_between_hands_and_after_disconnection():
    game = game_with_players(3)
    game.start_hand()
    game.remove_player("p1")
    for pid in ("p1", "new"):
        with pytest.raises(ValueError, match="already started"):
            game.add_player(pid, pid)
    while game.phase != "WAITING":
        game.place_action(game.current_turn, "fold")
    assert game.match_started
    with pytest.raises(ValueError, match="already started"):
        game.add_player("new", "New")


def test_disconnect_from_showdown_recalculates_side_pots_without_player_record():
    game = game_with_players(4, stack=100)
    game.hand_number = 1
    game.match_started = True
    game.community_cards = cards("2h 3c 7d 9s Jh")
    for pid, hole, amount in [("p1", "As Ad", 100), ("p2", "Ks Kd", 50),
                              ("p3", "Qs Qd", 100), ("p4", "Ts Td", 100)]:
        p = game.players[pid]
        p.hole_cards = cards(hole)
        p.stack = 100 - amount
        p.hand_contribution = amount
        p.all_in = True
    game.players["p4"].folded = True
    game.pot = 350
    game._resolve_showdown()
    assert game.pending_payout == {"p1": 350}
    game.remove_player("p1")
    assert "p1" not in game.players and "p1" not in game.player_order
    assert game.pending_payout == {"p2": 200, "p3": 150}
    assert "p1" not in repr(game.snapshot())
    game.finalize_showdown()
    assert game.players["p2"].stack == 250
    assert game.players["p3"].stack == 150
    assert game._dead_bets == []


def test_all_players_leaving_clears_hand_and_finishes_match():
    game = game_with_players(3)
    game.start_hand()
    for pid in list(game.players):
        game.remove_player(pid)
    assert game.players == {}
    assert game.player_order == []
    assert game._dead_bets == []
    assert game.pending_payout is None
    assert game.current_turn is None
    assert game.phase == "WAITING" and game.match_complete


def test_departed_raisers_uncalled_excess_leaves_table_but_matched_chips_pay_out():
    game = game_with_players(3, stack=100)
    game.start_hand()
    game.place_action("p1", "raise", 100)
    game.remove_player("p1")
    assert game.current_turn == "p2"
    game.place_action("p2", "fold")
    assert game.phase == "WAITING"
    assert game.players["p2"].stack == 90
    assert game.players["p3"].stack == 130
    assert game._dead_bets == []


def test_forfeited_side_pot_is_not_lost_when_all_its_eligible_players_leave():
    game = game_with_players(4, stack=100)
    game.hand_number = 1
    game.match_started = True
    game.community_cards = cards("2h 3c 7d 9s Jh")
    for pid, hole, amount in [("p1", "As Ad", 100), ("p2", "Ks Kd", 100),
                              ("p3", "Qs Qd", 50), ("p4", "Ts Td", 50)]:
        player = game.players[pid]
        player.hole_cards = cards(hole)
        player.stack = 100 - amount
        player.hand_contribution = amount
        player.all_in = True
    game.pot = 300
    game._resolve_showdown()
    game.remove_player("p1")
    game.remove_player("p2")
    assert game.pending_payout == {"p3": 300}
    game.finalize_showdown()
    assert sum(p.stack for p in game.players.values()) == 400


def test_websocket_rejects_seventh_player_but_allows_observer():
    with TestClient(server.app) as client, ExitStack() as stack:
        for i in range(6):
            bot = stack.enter_context(client.websocket_connect("/ws"))
            bot.send_json({"type": "join", "player_id": str(i), "name": str(i)})
            assert bot.receive_json()["type"] == "state"
        extra = stack.enter_context(client.websocket_connect("/ws"))
        extra.send_json({"type": "join", "player_id": "extra", "name": "Extra"})
        assert "Table is full" in extra.receive_json()["message"]
        extra.send_json({"type": "observe"})
        assert len(extra.receive_json()["payload"]["players"]) == 6
        assert "extra" not in server.connections


def test_start_locks_joining_before_delayed_deal_and_while_paused():
    server.MIN_HAND_GAP_SECONDS = 60
    with TestClient(server.app) as client:
        with client.websocket_connect("/ws") as observer, client.websocket_connect("/ws") as extra:
            server.engine.add_player("a", "A")
            server.engine.add_player("b", "B")
            observer.send_json({"type": "observe"})
            observer.receive_json()
            observer.send_json({"type": "resume"})
            state = observer.receive_json()["payload"]
            assert state["hand_number"] == 0 and server.engine.match_started
            observer.send_json({"type": "pause"})
            assert observer.receive_json()["payload"]["paused"]
            extra.send_json({"type": "join", "player_id": "late", "name": "Late"})
            assert "already started" in extra.receive_json()["message"]


def test_disconnected_bot_removed_from_state_and_cannot_rejoin_until_restart():
    with TestClient(server.app) as client:
        with client.websocket_connect("/ws") as observer, client.websocket_connect("/ws") as one:
            with client.websocket_connect("/ws") as two:
                _seat_two_bots_and_deal(observer, one, two)
            state = observer.receive_json()["payload"]
            assert [p["id"] for p in state["players"]] == ["bot-1"]
            assert "bot-2" not in server.connections
            assert "bot-2" not in server.engine.players
            assert state["match_complete"]
            with client.websocket_connect("/ws") as returning:
                returning.send_json({"type": "join", "player_id": "bot-2", "name": "Back"})
                assert "already started" in returning.receive_json()["message"]
                observer.send_json({"type": "restart_match"})
                assert observer.receive_json()["payload"]["hand_number"] == 0
                assert not server.engine.match_started
                returning.send_json({"type": "join", "player_id": "bot-2", "name": "Back"})
                assert returning.receive_json()["type"] == "state"


def test_failed_broadcast_removes_player_and_refreshes_remaining_clients():
    class Socket:
        def __init__(self, fail=False):
            self.fail = fail
            self.messages = []

        async def send_json(self, message):
            if self.fail:
                raise RuntimeError("Disconnected")
            self.messages.append(message)

    async def scenario():
        server.engine.add_player("a", "A")
        server.engine.add_player("b", "B")
        good, bad = Socket(), Socket(True)
        server.connections.update(a=good, b=bad)
        await server.broadcast_state()
        assert list(server.engine.players) == ["a"]
        assert list(server.connections) == ["a"]
        assert [p["id"] for p in good.messages[-1]["payload"]["players"]] == ["a"]
    asyncio.run(scenario())
