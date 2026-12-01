import random
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from enum import Enum
from itertools import combinations
from typing import Iterable, Optional


class Suit(Enum):
    HEARTS = "hearts"
    DIAMONDS = "diamonds"
    CLUBS = "clubs"
    SPADES = "spades"


@dataclass(frozen=True)
class Card:
    rank: int
    suit: Suit

    def __str__(self) -> str:
        rank_name = {11: "J", 12: "Q", 13: "K", 14: "A"}.get(self.rank, str(self.rank))
        return f"{rank_name}{self.suit.value[0].upper()}"

    def to_dict(self) -> dict:
        return {"rank": self.rank, "suit": self.suit.value, "label": str(self)}


@dataclass
class Player:
    player_id: str
    name: str
    stack: int
    hole_cards: list[Card] = field(default_factory=list)
    folded: bool = False
    all_in: bool = False
    bet: int = 0
    hand_contribution: int = 0
    connected: bool = True
    profit_loss: int = 0
    hands_played: int = 0

    def reset_for_hand(self) -> None:
        self.hole_cards = []
        self.folded = self.stack == 0
        self.all_in = False
        self.bet = 0
        self.hand_contribution = 0


class PokerEngine:
    """Rules engine for one no-limit Texas Hold'em table.

    ``pot`` is never client supplied: it includes players' contributions
    and anonymous forfeited wagers. ``amount`` for a raise is the desired total bet
    for the current betting round, not an additional amount.
    """

    MAX_PLAYERS = 20

    def __init__(self, starting_stack: int = 1000, small_blind: int = 10, big_blind: int = 20, max_hands: int = 100, max_players: int = 6):
        if type(max_players) is not int or not 2 <= max_players <= self.MAX_PLAYERS:
            raise ValueError("max_players must be an integer between 2 and 20")
        self.max_players = max_players
        self.match_started = False
        # Anonymous [street bet, hand contribution] for forfeited seats.
        # No disconnected player objects, identities, or cards are retained.
        self._dead_bets: list[list[int]] = []
        if any(type(value) is not int for value in (starting_stack, small_blind, big_blind)):
            raise ValueError("Stacks and blinds must be integer chip amounts")
        if min(starting_stack, small_blind, big_blind) <= 0 or small_blind > big_blind:
            raise ValueError("Stacks and blinds must be positive, with small blind <= big blind")
        self.starting_stack, self.small_blind, self.big_blind = starting_stack, small_blind, big_blind
        if type(max_hands) is not int or max_hands <= 0:
            raise ValueError("max_hands must be a positive integer")
        self.max_hands = max_hands
        self.hands_completed = 0
        self._bankroll_finished = False
        self.match_number = 1
        self._settled_hand_number = -1
        self.players: OrderedDict[str, Player] = OrderedDict()
        self.player_order: list[str] = []
        self.phase = "WAITING"
        self.community_cards: list[Card] = []
        self.deck: list[Card] = []
        self.pot = 0
        self.current_bet = 0
        self.minimum_raise = big_blind
        self.current_turn: Optional[str] = None
        self.dealer_index = -1
        self.last_big_blind: Optional[str] = None
        self.small_blind_player: Optional[str] = None
        self.big_blind_player: Optional[str] = None
        self.round_acted: set[str] = set()
        # Bet faced when each player last acted; cumulative short all-ins
        # can reopen action once that player faces a full raise.
        self.acted_at: dict[str, int] = {}
        self.last_action: Optional[dict] = None
        self.hand_number = 0
        # Set by _resolve_showdown() for a contested pot: the phase holds at
        # SHOWDOWN with hole cards revealed until finalize_showdown() applies
        # this payout and reopens the table, giving observers time to react.
        self.pending_payout: Optional[dict[str, int]] = None

    def add_player(self, player_id: str, name: str) -> bool:
        if not player_id or not name:
            raise ValueError("Player id and name are required")
        if player_id in self.players:
            self.players[player_id].connected = True
            self.players[player_id].name = name
            if player_id not in self.player_order:
                self.player_order.append(player_id)
            return False
        if self.match_started:
            raise ValueError("Match already started; new players cannot join until the next lobby")
        if len(self.players) >= self.max_players:
            raise ValueError(f"Table is full; max players is {self.max_players}")
        self.players[player_id] = Player(player_id, name, self.starting_stack)
        self.player_order.append(player_id)
        return True

    def remove_player(self, player_id: str) -> None:
        player = self.players.get(player_id)
        if player is None:
            return
        seat = self.player_order.index(player_id)
        if self.phase != "WAITING" and player.hand_contribution:
            self._dead_bets.append([player.bet, player.hand_contribution])
        del self.players[player_id]
        self.player_order.remove(player_id)
        if seat <= self.dealer_index:
            self.dealer_index -= 1
        self.round_acted.discard(player_id)
        self.acted_at.pop(player_id, None)
        for field_name in ("small_blind_player", "big_blind_player", "last_big_blind"):
            if getattr(self, field_name) == player_id:
                setattr(self, field_name, None)
        self.last_action = None
        if self.current_turn == player_id:
            self.current_turn = self._next_actor(seat - 1)
        if self.phase == "SHOWDOWN":
            # A disconnect forfeits even an all-in or revealed hand.
            self.pending_payout = None
            self._return_uncalled_bet()
            self._resolve_showdown()
        elif self.phase != "WAITING":
            self._finish_if_ready()
        if self.phase == "WAITING" and self.match_started:
            self._bankroll_finished = sum(p.stack > 0 for p in self.players.values()) < 2

    def _build_deck(self) -> list[Card]:
        deck = [Card(rank, suit) for suit in Suit for rank in range(2, 15)]
        random.shuffle(deck)
        return deck

    def _in_hand(self, player_id: str) -> bool:
        player = self.players[player_id]
        return bool(player.hole_cards) and not player.folded

    def _can_act(self, player_id: str) -> bool:
        player = self.players[player_id]
        return self._in_hand(player_id) and player.connected and not player.all_in

    def _next_matching(self, start_index: int, predicate) -> Optional[str]:
        if not self.player_order:
            return None
        for offset in range(1, len(self.player_order) + 1):
            candidate = self.player_order[(start_index + offset) % len(self.player_order)]
            if predicate(candidate):
                return candidate
        return None

    def _next_in_hand(self, start_index: int) -> Optional[str]:
        return self._next_matching(start_index, self._in_hand)

    def _next_actor(self, start_index: int) -> Optional[str]:
        return self._next_matching(start_index, self._can_act)

    def can_start_hand(self) -> bool:
        return self.phase == "WAITING" and not self.match_complete and sum(p.connected and p.stack > 0 for p in self.players.values()) >= 2

    @property
    def match_complete(self) -> bool:
        return self.hands_completed >= self.max_hands or self._bankroll_finished

    def _commit(self, player_id: str, amount: int) -> int:
        player = self.players[player_id]
        contribution = min(amount, player.stack)
        player.stack -= contribution
        player.bet += contribution
        player.hand_contribution += contribution
        self.pot += contribution
        if player.stack == 0:
            player.all_in = True
        return contribution

    def start_hand(self) -> dict:
        if self.hand_number >= self.max_hands:
            raise ValueError("Hand limit reached; ask the instructor to restart the match")
        if self.match_complete:
            raise ValueError("Match complete; ask the instructor to restart the match")
        if not self.can_start_hand():
            raise ValueError("An idle table and at least two connected players with chips are required to start a hand")
        self.hand_number += 1
        self.match_started = True
        self._dead_bets.clear()
        self.phase, self.community_cards, self.pot = "PREFLOP", [], 0
        self.current_bet, self.minimum_raise, self.round_acted, self.acted_at = 0, self.big_blind, set(), {}
        self.deck = self._build_deck()
        for player in self.players.values():
            player.reset_for_hand()
        next_dealer = self._next_matching(self.dealer_index, lambda pid: self.players[pid].connected and self.players[pid].stack > 0)
        self.dealer_index = self.player_order.index(next_dealer)
        participants = [pid for pid in self.player_order if self.players[pid].connected and self.players[pid].stack > 0]
        if len(participants) == 2 and self.last_big_blind in participants:
            # Also handles the transition from multi-way to heads-up: the
            # surviving previous big blind must not pay it twice in a row.
            self.dealer_index = self.player_order.index(self.last_big_blind)
        # Deal clockwise starting left of the button (button receives last).
        seats = self.player_order[self.dealer_index + 1:] + self.player_order[:self.dealer_index + 1]
        participants = [pid for pid in seats if pid in participants]
        for _ in range(2):
            for pid in participants:
                self.players[pid].hole_cards.append(self.deck.pop())
        dealer = self.dealer
        if len(participants) == 2:
            small_blind, big_blind = dealer, self._next_in_hand(self.dealer_index)
        else:
            small_blind = self._next_in_hand(self.dealer_index)
            big_blind = self._next_in_hand(self.player_order.index(small_blind))
        self.small_blind_player, self.big_blind_player = small_blind, big_blind
        self._commit(small_blind, self.small_blind)
        self._commit(big_blind, self.big_blind)
        self.last_big_blind = big_blind
        # The bring-in remains a full big blind even when it is posted short.
        self.current_bet = self.big_blind
        self.current_turn = self._next_actor(self.player_order.index(big_blind))
        self.last_action = {"type": "deal", "dealer": dealer, "small_blind": small_blind, "big_blind": big_blind}
        self._finish_if_ready()
        return self.snapshot()

    def _begin_round(self) -> None:
        self.round_acted.clear()
        self.acted_at.clear()
        self.current_bet, self.minimum_raise = 0, self.big_blind
        for player in self.players.values():
            player.bet = 0
        for wager in self._dead_bets:
            wager[0] = 0

    def _burn_and_deal(self, count: int) -> None:
        self.deck.pop()
        self.community_cards.extend(self.deck.pop() for _ in range(count))

    def _advance_phase(self) -> None:
        if self.phase == "PREFLOP":
            self.phase, count = "FLOP", 3
        elif self.phase == "FLOP":
            self.phase, count = "TURN", 1
        elif self.phase == "TURN":
            self.phase, count = "RIVER", 1
        else:
            self.phase = "SHOWDOWN"
            self.current_turn = None
            self._resolve_showdown()
            return
        self._begin_round()
        self._burn_and_deal(count)
        self.current_turn = self._next_actor(self.dealer_index)

    def _round_complete(self) -> bool:
        contenders = [pid for pid in self.player_order if self._in_hand(pid)]
        if len(contenders) <= 1:
            return True
        actors = [pid for pid in contenders if self._can_act(pid)]
        if len(actors) <= 1:
            # No dry side-pot betting. Only a call/fold decision against an
            # actual outstanding wager remains before running out the board.
            return not actors or self.players[actors[0]].bet >= max(self.players[pid].bet for pid in contenders)
        return all(self.players[pid].all_in or (pid in self.round_acted and self.players[pid].bet == self.current_bet) for pid in contenders)

    def _finish_if_ready(self) -> None:
        while self.phase not in ("WAITING", "SHOWDOWN") and self._round_complete():
            self._return_uncalled_bet()
            if len([pid for pid in self.player_order if self._in_hand(pid)]) <= 1:
                self._resolve_showdown()
                return
            self._advance_phase()
            if self.phase in ("WAITING", "SHOWDOWN"):
                return

    def _return_uncalled_bet(self) -> None:
        """Return the part of a wager no other player matched, including folds."""
        ordered = sorted([(p.bet, p) for p in self.players.values()] + [(w[0], w) for w in self._dead_bets], key=lambda item: item[0], reverse=True)
        if len(ordered) < 2:
            return
        wager, player = ordered[0]
        excess = wager - ordered[1][0]
        if excess:
            if isinstance(player, Player):
                player.bet -= excess
                player.hand_contribution -= excess
                player.stack += excess
                player.all_in = False
            else:
                # Uncalled chips leave the table with the removed player.
                player[0] -= excess
                player[1] -= excess
            self.pot -= excess

    def place_action(self, player_id: str, action: str, amount: int = 0) -> dict:
        if self.phase == "WAITING":
            return {"ok": False, "error": "No hand is in progress"}
        if self.phase == "SHOWDOWN":
            return {"ok": False, "error": "Hand is at showdown; waiting for payout"}
        if not isinstance(player_id, str) or player_id not in self.players or player_id != self.current_turn:
            return {"ok": False, "error": "It is not this player's turn"}
        if not isinstance(action, str) or action not in {"fold", "check", "call", "raise", "bet"} or type(amount) is not int or amount < 0:
            return {"ok": False, "error": "Invalid action payload"}
        if action in {"fold", "check", "call"} and amount != 0:
            return {"ok": False, "error": "Only bet or raise accepts an amount"}
        if action == "bet" and self.current_bet != 0:
            return {"ok": False, "error": "Use raise when facing an existing bet"}
        player = self.players[player_id]
        if not self._can_act(player_id):
            return {"ok": False, "error": "Player can no longer act"}
        if action == "fold":
            player.folded = True
            self.last_action = {"type": "fold", "player": player_id}
        elif action == "check":
            if player.bet != self.current_bet:
                return {"ok": False, "error": "Cannot check while facing a bet"}
            self.last_action = {"type": "check", "player": player_id}
        elif action == "call":
            paid = self._commit(player_id, self.current_bet - player.bet)
            self.last_action = {"type": "call", "player": player_id, "amount": paid}
        else:
            if not any(pid != player_id and self._can_act(pid) for pid in self.player_order):
                return {"ok": False, "error": "Cannot bet or raise against only all-in opponents"}
            if amount <= self.current_bet:
                return {"ok": False, "error": "Raise target must exceed the current bet"}
            if amount > player.bet + player.stack:
                return {"ok": False, "error": "Raise exceeds available stack"}
            raise_size, is_all_in = amount - self.current_bet, amount == player.bet + player.stack
            if raise_size < self.minimum_raise and not is_all_in:
                return {"ok": False, "error": f"Raise must increase the bet by at least {self.minimum_raise}"}
            # A check does not prevent raising an opening short all-in.
            faced = self.acted_at.get(player_id)
            if faced is not None and faced > 0 and self.current_bet - faced < self.minimum_raise:
                return {"ok": False, "error": "A short all-in did not reopen raising"}
            paid = self._commit(player_id, amount - player.bet)
            self.current_bet = player.bet
            if raise_size >= self.minimum_raise:
                self.minimum_raise = raise_size
                self.round_acted = {player_id}
            self.last_action = {"type": "raise", "player": player_id, "amount": paid, "target": amount}
        self.round_acted.add(player_id)
        self.acted_at[player_id] = self.current_bet
        phase_before_completion = self.phase
        self._finish_if_ready()
        if self.phase != "WAITING" and self.phase == phase_before_completion:
            self.current_turn = self._next_actor(self.player_order.index(player_id))
            self._finish_if_ready()
        return {"ok": True, "phase": self.phase, "pot": self.pot, "current_turn": self.current_turn, "action": self.last_action, "state": self.snapshot(player_id)}

    def _resolve_showdown(self) -> None:
        contenders = [pid for pid in self.player_order if self._in_hand(pid)]
        if len(contenders) <= 1:
            if contenders:
                winner = contenders[0]
                self.last_action = {"type": "payout", "winners": [winner], "pot": self.pot}
            self._pay_out({contenders[0]: self.pot} if contenders else {})
            return
        scores = {pid: self.evaluate_best_hand(self.players[pid].hole_cards + self.community_cards) for pid in contenders}
        payouts: dict[str, int] = {}
        previous = 0
        contributions = [p.hand_contribution for p in self.players.values()] + [w[1] for w in self._dead_bets]
        for level in sorted({amount for amount in contributions if amount}):
            layer = (level - previous) * sum(amount >= level for amount in contributions)
            eligible = [pid for pid in contenders if self.players[pid].hand_contribution >= level]
            if not eligible:
                # A side pot whose eligible seats all forfeited goes to the
                # remaining contenders who matched the most chips.
                highest = max(self.players[pid].hand_contribution for pid in contenders)
                eligible = [pid for pid in contenders if self.players[pid].hand_contribution == highest]
            if eligible:
                best = max(scores[pid] for pid in eligible)
                winners = [pid for pid in eligible if scores[pid] == best]
                share, remainder = divmod(layer, len(winners))
                for pid in winners:
                    payouts[pid] = payouts.get(pid, 0) + share
                ordered = [pid for pid in self.player_order[self.dealer_index + 1:] + self.player_order[:self.dealer_index + 1] if pid in winners]
                for pid in ordered[:remainder]:
                    payouts[pid] += 1
            previous = level
        self.last_action = {"type": "payout", "winners": list(payouts), "payouts": payouts, "pot": self.pot}
        # A contested pot holds at SHOWDOWN with hole cards revealed and
        # stacks untouched; finalize_showdown() applies payouts once the
        # server-side reveal delay elapses.
        self.pending_payout = payouts
        self.current_turn, self.phase = None, "SHOWDOWN"

    def finalize_showdown(self) -> None:
        if self.phase != "SHOWDOWN" or self.pending_payout is None:
            return
        self._pay_out(self.pending_payout)
        self.pending_payout = None

    def _pay_out(self, payouts: dict[str, int]) -> None:
        """Settle remaining dealt players once and discard anonymous wagers."""
        if self._settled_hand_number == self.hand_number:
            return
        for pid, player in self.players.items():
            if player.hole_cards:
                won = payouts.get(pid, 0)
                player.stack += won
                player.profit_loss += won - player.hand_contribution
                player.hands_played += 1
        self._settled_hand_number = self.hand_number
        self.hands_completed += 1
        self._dead_bets.clear()
        self._bankroll_finished = sum(p.stack > 0 for p in self.players.values()) < 2
        self.pot, self.current_turn, self.phase = 0, None, "WAITING"

    @property
    def dealer(self) -> Optional[str]:
        return self.player_order[self.dealer_index] if self.player_order and self.dealer_index >= 0 else None

    def snapshot(self, player_id: Optional[str] = None) -> dict:
        players = []
        for pid, p in self.players.items():
            reveal = player_id == pid or (self.phase == "SHOWDOWN" and not p.folded)
            cards = [c.to_dict() for c in p.hole_cards] if reveal else [{"rank": "?", "suit": "?", "label": "??"} for _ in p.hole_cards]
            players.append({"id": p.player_id, "name": p.name, "stack": p.stack, "bet": p.bet, "folded": p.folded, "all_in": p.all_in, "connected": p.connected, "hole_cards": cards, "profit_loss": p.profit_loss, "hands_played": p.hands_played})
        return {"phase": self.phase, "pot": self.pot, "community_cards": [c.to_dict() for c in self.community_cards], "players": players, "current_turn": self.current_turn, "dealer": self.dealer, "small_blind_player": self.small_blind_player, "big_blind_player": self.big_blind_player, "hand_number": self.hand_number, "last_action": self.last_action, "small_blind": self.small_blind, "big_blind": self.big_blind, "current_bet": self.current_bet, "minimum_raise": self.minimum_raise,
                "starting_stack": self.starting_stack, "max_hands": self.max_hands,
                "hands_completed": self.hands_completed, "match_complete": self.match_complete}

    @staticmethod
    def _straight_high(ranks: list[int]) -> Optional[int]:
        unique = set(ranks)
        for high in range(14, 4, -1):
            if set(range(high - 4, high + 1)).issubset(unique):
                return high
        return 5 if {14, 2, 3, 4, 5}.issubset(unique) else None

    @staticmethod
    def _evaluate_five(cards: tuple[Card, ...]) -> tuple[int, tuple[int, ...]]:
        ranks = sorted((c.rank for c in cards), reverse=True)
        counts = Counter(ranks)
        flush, straight = len({c.suit for c in cards}) == 1, PokerEngine._straight_high(ranks)
        if flush and straight:
            return 8, (straight,)
        groups = sorted(((count, rank) for rank, count in counts.items()), reverse=True)
        if groups[0][0] == 4:
            return 7, (groups[0][1], groups[1][1])
        if groups[0][0] == 3 and groups[1][0] == 2:
            return 6, (groups[0][1], groups[1][1])
        if flush:
            return 5, tuple(ranks)
        if straight:
            return 4, (straight,)
        if groups[0][0] == 3:
            return 3, (groups[0][1], *sorted((r for r in ranks if r != groups[0][1]), reverse=True))
        if groups[0][0] == groups[1][0] == 2:
            return 2, (groups[0][1], groups[1][1], groups[2][1])
        if groups[0][0] == 2:
            pair = groups[0][1]
            return 1, (pair, *sorted((r for r in ranks if r != pair), reverse=True))
        return 0, tuple(ranks)

    @staticmethod
    def evaluate_best_hand(cards: Iterable[Card]) -> tuple[int, list[int]]:
        card_list = list(cards)
        if len(card_list) < 5:
            return 0, sorted((c.rank for c in card_list), reverse=True)
        rank, breakers = max(PokerEngine._evaluate_five(combo) for combo in combinations(card_list, 5))
        return rank, list(breakers)
