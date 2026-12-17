# backend/bot/src/game/game_session.py
"""
GameSession — one heads-up hand against the bot, played under the abstracted
rules the blueprint was trained on.

Design notes
------------
* All persistent state lives in `self.data`, a plain JSON-serialisable dict.
  PokerGame / CardAbstraction are stateless helpers rebuilt on construction,
  so a session round-trips cleanly through any SessionStore.
* Player frame matches training: player 0 = SB/button (acts first preflop,
  "ip"), player 1 = BB (acts first postflop, "oop"). `human_seat` records
  which of those the human is this hand; it alternates each hand.
* Each hand starts both players at STARTING_STACK (the blueprint assumes ~200
  effective). Cross-hand profit/loss is tracked separately in `human_net`.
* Cards are stored in engine format (SuitRank); conversion to display format
  happens only in public_view().
"""

from ..cfr.keys import history_tags, logged_patterns
import copy
import json
import os
import logging
import math

_LOG = logging.getLogger(__name__)

from ..cfr.poker_game import (
    PokerGame, STARTING_STACK, _is_custom, _custom_total, make_custom_action)
from ..cfr.keys import action_char, make_info_set_key, spr_bucket
from ..cfr.keys import STREET_NAMES as _STREET_NAMES, BOARD_COUNT as _BOARD_COUNT
from ..cfr import translation
from ..abstractions.card_abstractions import shared_card_abstraction
from ..abstractions.hand_evaluator import HandEvaluator, RANK_MAP
from .cards import shuffled_deck, to_display_list
from .range_tracker import RangeTracker

BIG_BLIND = 2

_RANK_NAMES = {
    '2': 'Two', '3': 'Three', '4': 'Four', '5': 'Five', '6': 'Six', '7': 'Seven',
    '8': 'Eight', '9': 'Nine', 'T': 'Ten', 'J': 'Jack', 'Q': 'Queen',
    'K': 'King', 'A': 'Ace',
}
_RANK_PLURAL = {
    '2': 'Twos', '3': 'Threes', '4': 'Fours', '5': 'Fives', '6': 'Sixes',
    '7': 'Sevens', '8': 'Eights', '9': 'Nines', 'T': 'Tens', 'J': 'Jacks',
    'Q': 'Queens', 'K': 'Kings', 'A': 'Aces',
}
_HAND_TYPE_LABEL = {
    'high_card': 'High card', 'pair': 'Pair', 'two_pair': 'Two pair',
    'three_of_kind': 'Three of a kind', 'straight': 'Straight', 'flush': 'Flush',
    'full_house': 'Full house', 'four_of_kind': 'Four of a kind',
    'straight_flush': 'Straight flush',
}


def _read_group_label(hand, relevant):
    """Poker-shorthand label for a hole-card combo (two engine SuitRank cards,
    e.g. ('HA','CK')), collapsing strategically-equivalent suits. `relevant` is
    the set of flush-relevant board suits ('H'/'D'/'C'/'S'). Ranks come first
    (high then low); any flush-suit letter is appended at the END, so the label
    reads cleanly and consistently (never a suit wedged between the ranks):

      rainbow board:  AcAs -> 'AA'   AhKh -> 'AKs'   AhKc -> 'AKo'
      flush (e.g. heart) board:
        AhKh -> 'AKh'    suited in the flush suit (a flush / flush draw)
        AhKc -> 'AKoh'   offsuit, holding one heart (a flush card / blocker)
        AcKs -> 'AKo'    offsuit, no heart
        AsKs -> 'AKs'    suited, but not the flush suit
        AhAc -> 'AAh'    pair holding the heart ace (a blocker)
    """
    (s1, r1), (s2, r2) = sorted(((c[0], c[1]) for c in hand),
                                key=lambda sr: -RANK_MAP[sr[1]])
    # Flush-suit letter(s) actually held, sorted for a stable label (a board can
    # carry two draws), appended at the very end of the token.
    suit_tag = ''.join(sorted(s.lower() for s in {s1, s2} if s in relevant))
    if r1 == r2:                                   # pair: 'AA', or 'AAh'
        return f"{r1}{r2}{suit_tag}"
    if s1 == s2:                                   # suited
        # 'AKh' when it IS the flush suit (draw/flush); plain 'AKs' otherwise.
        return f"{r1}{r2}{s1.lower()}" if s1 in relevant else f"{r1}{r2}s"
    return f"{r1}{r2}o{suit_tag}"                  # offsuit: 'AKo', or 'AKoh'


class GameError(Exception):
    """Raised on an illegal request (bad action, wrong turn, ...)."""


# Single source of truth for the GameSession constructor defaults. __init__,
# .new, and .from_dict all reference these so a future change to either value
# only needs editing one place (a previous bug class: constructors out of sync
# silently produce engines that don't match the persisted state).
_DEFAULT_MENU_MODE = 'control'
_DEFAULT_MAX_RAISES_PER_STREET = float('inf')
_DEFAULT_KEY_FORMAT = 'v2'
# Aggressions per street the blueprint TRAINS under (PokerGame's default
# max_raises_per_street=2 -> 1 bet + 2 raises). Live play uncaps re-raises, so the
# preflop cap jam (capped_pj) is placed here, at the trained cap, not at the engine's.
_TRAINED_AGGRESSIONS = 3


def session_kwargs(blueprint_db):
    """The GameSession arguments that bind a session to a blueprint: its menu mode,
    key format and verified card-abstraction directory. Every reader of a blueprint
    must build keys and buckets the way it was trained, so the transport builds
    sessions with **session_kwargs(db) instead of passing these one by one."""
    from ..abstractions.sizing import db_menu_mode
    from ..abstractions.abstraction_set import resolve_abstraction_dir
    from ..cfr.keys import db_key_format
    return {'menu_mode': db_menu_mode(blueprint_db),
            'key_format': db_key_format(blueprint_db),
            'abstraction_dir': resolve_abstraction_dir(blueprint_db, 'GameSession')}


class GameSession:
    def __init__(self, data, strategy_fn=None, menu_mode=_DEFAULT_MENU_MODE,
                 max_raises_per_street=_DEFAULT_MAX_RAISES_PER_STREET,
                 hero_strategy_fn=None, key_format=_DEFAULT_KEY_FORMAT,
                 abstraction_dir=None):
        self.data = data
        # The serving engine MUST use the same action abstraction the served
        # blueprint was trained under. Serving a 'capped' blueprint through a
        # default (control) PokerGame re-introduces the voluntary all-in node the
        # capped arm never trained -> the blueprint lookup falls back to UNIFORM over
        # legal actions (incl. allin) -> the bot stray-jams at random. So thread the
        # blueprint's menu_mode through (the API passes db_menu_mode(BLUEPRINT_DB)).
        # LIVE play UNCAPS re-raises (max_raises_per_street=inf) so a human can
        # 5-bet/6-bet+ any amount on any street. Training/eval keep the trained cap
        # (default 2). The bot stays in its trained tree (no strategy mass on
        # beyond-cap raises); a faced all-in 5-bet is handled by the near-terminal
        # equity guard, a faced non-jam deep raise by the blueprint/translation
        # stopgap until the Phase-4 deep-raise solver. See PokerGame.__init__.
        # max_raises_per_street defaults to inf (LIVE serving — uncapped re-raises);
        # tests pass the trained cap (2) to exercise the capped-engine invariants.
        from ..abstractions.sizing import game_kwargs
        self.game = PokerGame(**game_kwargs(menu_mode),
                              max_raises_per_street=max_raises_per_street)
        self.menu_mode = menu_mode
        from ..abstractions.sizing import has_preflop_cap_jam
        self._cap_jam = has_preflop_cap_jam(menu_mode)
        # The blueprint's key format ('v2' / 'spr5': flop/turn keys carry the street-start
        # SPR bucket) and card abstraction (None = the root v2 tables). One shared
        # CardAbstraction per directory: the baked tables are loaded once per process,
        # not once per request (a session is rebuilt from JSON on every request).
        spr_bucket(key_format, 0, 3.0)               # validates the format name
        self.key_format = key_format
        if 'street_patterns' not in self.data:
            self.data['street_patterns'] = logged_patterns(self.data.get('action_log', []))
        self.cards = shared_card_abstraction(abstraction_dir)
        self.evaluator = HandEvaluator()
        # Opponent model for the hand-level range tracker (Phase 3). A callback
        # strategy_fn(key, legal)->probs; the live API injects the blueprint's
        # average strategy. None disables tracking (the tracker is never built),
        # so DB-free callers (tests, the strategy explorer) are unaffected. Never
        # serialised -- it's a rebuilt helper like self.game / self.cards.
        self.strategy_fn = strategy_fn
        # Phase 6 (design C1): the bot's OWN range (hero reach -> the river solve's hero_range)
        # must be tracked under the BLUEPRINT -- what the bot actually plays -- NOT the opponent
        # model. When exploitation swaps strategy_fn to the human model, hero_strategy_fn stays the
        # blueprint so the bot's self-belief (and the +207 mbb river solver) isn't corrupted.
        # Defaults to strategy_fn -> off the exploit path BOTH are the blueprint, unchanged.
        self.hero_strategy_fn = hero_strategy_fn if hero_strategy_fn is not None else strategy_fn

    # ------------------------------------------------------------------
    # Construction / serialisation
    # ------------------------------------------------------------------

    @classmethod
    def new(cls, session_id, player_id, strategy_fn=None,
            menu_mode=_DEFAULT_MENU_MODE,
            max_raises_per_street=_DEFAULT_MAX_RAISES_PER_STREET,
            hero_strategy_fn=None, key_format=_DEFAULT_KEY_FORMAT,
            abstraction_dir=None):
        session = cls({
            'session_id': session_id,
            'player_id': player_id,
            'human_net': 0.0,
        }, strategy_fn=strategy_fn, menu_mode=menu_mode,
            max_raises_per_street=max_raises_per_street, hero_strategy_fn=hero_strategy_fn,
            key_format=key_format, abstraction_dir=abstraction_dir)
        session._deal_hand(hand_number=1, human_seat=0)
        return session

    @classmethod
    def from_dict(cls, data, strategy_fn=None,
                  menu_mode=_DEFAULT_MENU_MODE,
                  max_raises_per_street=_DEFAULT_MAX_RAISES_PER_STREET,
                  hero_strategy_fn=None, key_format=_DEFAULT_KEY_FORMAT,
                  abstraction_dir=None):
        # Deep-copy so the live session never aliases the stored dict's nested
        # lists/dicts (history, action_log, community, opp_range, ...). Without
        # this, in-place mutations would leak into the store before put() and a
        # mid-apply failure could corrupt the persisted state.
        return cls(copy.deepcopy(data), strategy_fn=strategy_fn, menu_mode=menu_mode,
                   max_raises_per_street=max_raises_per_street, hero_strategy_fn=hero_strategy_fn,
                   key_format=key_format, abstraction_dir=abstraction_dir)

    def to_dict(self):
        return self.data

    def start_next_hand(self):
        """Deal the next hand; the button (SB) alternates."""
        if self.data['status'] != 'hand_over':
            raise GameError("Current hand is not over.")
        self._deal_hand(
            hand_number=self.data['hand_number'] + 1,
            human_seat=1 - self.data['human_seat'])

    def _deal_hand(self, hand_number, human_seat):
        deck = shuffled_deck()
        d = self.data
        d['hand_number'] = hand_number
        d['human_seat'] = human_seat
        d['p0_cards'] = deck[0:2]
        d['p1_cards'] = deck[2:4]
        d['community'] = deck[4:9]
        d['street'] = 0
        d['history'] = []
        d['bet_pattern'] = ''
        d['starting_pot'] = 3.0                  # SB(1) + BB(2)
        d['p0_invested'] = 0.0
        d['p1_invested'] = 0.0
        d['p0_stack'] = float(STARTING_STACK - 1)
        d['p1_stack'] = float(STARTING_STACK - 2)
        d['status'] = 'in_hand'
        d['action_log'] = []
        d['street_patterns'] = ['', '', '', '']
        d['bot_debug'] = []          # per-hand bot decision trace (debug overlay)
        d['result'] = None
        d['revealed_board'] = 0
        d['last_action_street'] = 0   # street (0=pf..3=river) of the most recent betting action; the
                                      # all-in runout adds no actions, so the LAST one is the all-in
                                      # street (AIVAT c3). See recap_from_session / aivat.py.
        d['folder_seat'] = None       # seat that folded this hand, or None (AIVAT recap input)
        # Idempotency anchor for the leaderboard hand-end hook. Set to True
        # AFTER the hook records this hand; we must reset it here so the NEXT
        # hand isn't skipped (bug: without this reset, only hand 1 of a session
        # ever counted toward the +EV leaderboard).
        d['result_recorded'] = False
        # Recap timestamp anchor: pinned by the hand-end hook on the first
        # successful record, reused on retries so the hand-store handKey stays
        # deterministic. Must reset per hand (same family as `result_recorded`).
        d.pop('recap_ts_ms', None)
        # Pending off-grid bet translation, set by apply_action when the human's
        # last bet was custom-sized; consumed by the bot's NEXT decision. It must
        # NOT survive across hands -- seats flip on `start_next_hand`, so a
        # stale entry would contaminate the bot's first preflop decision of the
        # new hand with a phantom translation built from the previous hand's
        # betting line. (Same family of bug as the `result_recorded` carry-over.)
        d.pop('pending_translation', None)
        # Hand-level belief over the HUMAN's hole cards, from the bot's seat
        # (the bot knows its own cards, so they're removed from the combos).
        # Only built when an opponent model is available; None disables tracking.
        if self.strategy_fn is not None:
            bot_seat = 1 - human_seat
            bot_cards = d['p0_cards'] if bot_seat == 0 else d['p1_cards']
            d['opp_range'] = RangeTracker(bot_cards, self.cards).to_dict()
            # The bot's OWN blueprint-reach range, for the Phase-4 river solver
            # (hero range). hero_hole=() spans all hands -- the solver does not
            # condition on the human's cards; pairwise removal is left to the
            # showdown kernel. Built by observing the BOT's actions (below).
            d['bot_range'] = RangeTracker((), self.cards).to_dict()
        else:
            d['opp_range'] = None
            d['bot_range'] = None
        # Turn/river-entry snapshots of both beliefs (frozen before that street's
        # betting) that the subgame solvers consume; filled when the street is dealt.
        d['river_entry_opp'] = None
        d['river_chance_opp'] = None  # evaluation only: BEFORE the river is removed
        d['river_entry_bot'] = None
        d['turn_entry_opp'] = None
        d['turn_entry_bot'] = None
        # 1b (continual re-solving): set once the TURN solver deviates from the blueprint,
        # so the downstream RIVER solve HONORS the turn's promise (gadget-clamps to the
        # turn-solved reaches) instead of auto-exploiting -- otherwise the turn planned for
        # a river that won't happen (NN_LEAF_PLAN 6d thread 2).
        d['turn_deviated'] = False
        self._settle()

    # ------------------------------------------------------------------
    # Opponent range tracking (Phase 3)
    # ------------------------------------------------------------------

    def _load_range(self):
        rt = self.data.get('opp_range')
        return RangeTracker.from_dict(rt, self.cards) if rt is not None else None

    def _load_bot_range(self):
        rt = self.data.get('bot_range')
        return RangeTracker.from_dict(rt, self.cards) if rt is not None else None

    def _opp_position(self):
        """The human's position string (the opponent the tracker models)."""
        return 'ip' if self.data['human_seat'] == 0 else 'oop'

    def _bot_position(self):
        """The bot's position string (opposite of the human)."""
        return 'oop' if self.data['human_seat'] == 0 else 'ip'

    def opponent_read(self, k=8):
        """Bot's current belief about the human's hand: confidence + top-k hand
        GROUPS. Strategically-equivalent combos are merged given the board: suits
        are hidden unless flush-relevant, so e.g. all 6 pocket-aces collapse to
        'AA' on a rainbow board, but on a two-heart board the heart aces split out
        ('AAh'), and a heart flush draw shows 'AKh'. None when tracking is off."""
        tracker = self._load_range()
        if tracker is None:
            return None
        street = min(self.data['street'], 3)
        board = self.data['community'][:_BOARD_COUNT[street]]
        # A suit is flush-relevant when a hole card of it can still be part of a
        # 5-card flush: >=2 on the board pre-river (draw), >=3 on the river (made).
        thr = max(2, len(board) - 2)
        bcount = {}
        for c in board:
            bcount[c[0]] = bcount.get(c[0], 0) + 1
        relevant = {s for s, n in bcount.items() if n >= thr}

        agg = {}
        for h, p in zip(tracker.hands, tracker.normalized_weights()):
            if p <= 0.0:
                continue
            label = _read_group_label(h, relevant)
            agg[label] = agg.get(label, 0.0) + float(p)
        top = sorted(agg.items(), key=lambda kv: -kv[1])[:k]
        return {
            'confidence': round(tracker.confidence, 4),
            'topHands': [{'label': lab, 'prob': round(pr, 4)} for lab, pr in top],
        }

    # ------------------------------------------------------------------
    # Turn / action queries
    # ------------------------------------------------------------------

    def current_player(self):
        return self.game._acting_player(
            len(self.data['history']), self.data['street'])

    def is_human_turn(self):
        return (self.data['status'] == 'in_hand'
                and self.current_player() == self.data['human_seat'])

    def legal_actions(self):
        if self.data['status'] != 'in_hand':
            return []
        d = self.data
        actions = self.game.get_legal_actions(
            d['street'], d['history'], d['starting_pot'], self.current_player(),
            d['p0_stack'], d['p1_stack'], d['p0_invested'], d['p1_invested'])
        # LIVE affordance: let the HUMAN voluntarily fold even when checking is free
        # (a normal poker-client option). The trained abstraction omits it because
        # folding a free check is dominated, so CFR never needs it -- hence this is
        # gated to the human's turn and added HERE (not in the engine), leaving the
        # bot's option set and every blueprint key byte-identical to training. (An
        # untrained-key bot uses a passive check/call/fold fallback; if the bot saw a
        # free fold it could fold for free, so it must never see one.) `actions` may
        # be a cached engine list -- build a new list, don't mutate it.
        if (self.current_player() == d['human_seat']
                and 'check' in actions and 'fold' not in actions):
            actions = actions + ['fold']
        if self._at_preflop_cap():
            actions = self._cap_node_actions(actions)
        return actions

    # -- the preflop cap jam (capped_pj) ------------------------------------
    # The blueprint trains with 3 aggressions per street; facing the 4-bet (the 3rd)
    # a capped_pj player may fold, call or go all-in. Live play uncaps re-raises, so
    # the engine offers sized 5-bets here instead. Map them onto the trained node:
    # the bot plays exactly fold/call/allin, and any human 5-bet (sized, custom or a
    # jam) is recorded as 'a' so the bot answers it from the trained facing-jam key.

    def _at_preflop_cap(self):
        """True when the player to act faces the preflop 4-bet (the trained cap)."""
        d = self.data
        hist = d['history']
        if (not self._cap_jam or d['status'] != 'in_hand' or d['street'] != 0
                or not hist or 'allin' in hist or not hist[-1].startswith(('bet_', 'raise_'))):
            return False
        return sum(1 for a in hist if a.startswith(('bet_', 'raise_'))) == _TRAINED_AGGRESSIONS

    def _cap_jam_is_raise(self):
        """True when an all-in here commits more than a call (the trained jam exists)."""
        return self._action_cost('allin') > self._action_cost('call') + 1e-9

    def _cap_node_actions(self, actions):
        if self.current_player() != self.data['human_seat']:
            # The bot plays the trained node exactly: no untrained sized 5-bets.
            return (['fold', 'call', 'allin'] if self._cap_jam_is_raise()
                    else ['fold', 'call'])
        if 'allin' not in actions and self._cap_jam_is_raise():
            actions = actions + ['allin']            # the human may always jam here
        return actions

    def _tags(self):
        return history_tags(self.key_format, min(self.data['street'], 3),
                            self.data['street_patterns'])

    def _spr(self):
        """The SPR bucket this street's keys carry (spr5 flop/turn), else None. The
        street-start pot is d['starting_pot'] (bets fold into it at each new street)."""
        d = self.data
        return spr_bucket(self.key_format, min(d['street'], 3), d['starting_pot'])

    def _action_cost(self, action):
        d = self.data
        return self.game._action_cost(
            action, d['street'], d['history'], d['starting_pot'],
            self.current_player(), d['p0_invested'], d['p1_invested'])

    def _current_pot(self):
        d = self.data
        return self.game.calculate_current_pot(
            d['starting_pot'], d['history'], d['street'],
            d['p0_invested'], d['p1_invested'])

    def _node_grid(self, legal, include_allin=True):
        """The trained bet-size grid available at the current node, as a sorted
        [(char, frac), ...] on the eff_fraction axis (bet / pot-after-call).
        Built from the engine's real sizes so it is correct preflop (absolute
        ladders) and postflop (pot multipliers). Translation maps an off-grid
        custom bet onto these chars.

        include_allin=False drops the 'a' (all-in) edge -- used when snapping a
        SUB-stack custom bet (apply_action already normalizes an at/above-stack
        custom to 'allin'). Without this, a sub-stack near-shove whose pot-fraction
        lands closest to the all-in edge would be recorded as 'a' (BUG-016): the
        pattern/key + range tracker would claim the player shoved when money is still
        behind. A genuinely sub-stack bet must snap to the largest SIZED char."""
        pot = self._current_pot()
        to_call = self._action_cost('call') if 'call' in legal else 0.0
        grid = {}
        for a in legal:
            if a.startswith(('bet_', 'raise_')):
                frac = translation.eff_fraction(self._action_cost(a), to_call, pot)
                grid[action_char(a)] = frac
            elif a == 'allin' and include_allin:
                frac = translation.eff_fraction(self._action_cost('allin'), to_call, pot)
                grid['a'] = frac
        return sorted(grid.items(), key=lambda cf: cf[1])

    def _street_path_specs(self, street):
        """Realized CURRENT-street actions as subgame-solver navigation specs: a plain
        label ('check'/'call'/'fold'/'allin') or ('bet'|'raise', chips) for a sized
        action (chips = the additional cost when taken). d['history'] holds only the
        current street's actions, so this works for any postflop street; `street`
        selects the cost / acting-player convention. Returns [] off `street`."""
        d = self.data
        if d['street'] != street:
            return []
        specs, hist = [], d['history']
        for i, a in enumerate(hist):
            if a in ('check', 'call', 'fold', 'allin'):
                specs.append(a)
            else:
                cost = self.game._action_cost(
                    a, street, hist[:i], d['starting_pot'],
                    self.game._acting_player(i, street), d['p0_invested'], d['p1_invested'])
                specs.append(('raise' if a.startswith('raise') else 'bet', cost))
        return specs

    def _river_path_specs(self):
        """Realized river actions as solver navigation specs (street 3)."""
        return self._street_path_specs(3)

    def _turn_path_specs(self):
        """Realized turn actions as solver navigation specs (street 2)."""
        return self._street_path_specs(2)

    def custom_bounds(self):
        """Min/max legal raise-to TOTAL (CHIPS) for a custom bet/raise by the
        player to act, or None if no custom bet/raise is legal here. The API/UI
        validate a human custom amount against this."""
        if self.data['status'] != 'in_hand':
            return None
        d = self.data
        return self.game.custom_bet_bounds(
            d['street'], d['history'], d['starting_pot'], self.current_player(),
            d['p0_stack'], d['p1_stack'], d['p0_invested'], d['p1_invested'])

    # ------------------------------------------------------------------
    # Applying actions
    # ------------------------------------------------------------------

    def apply_action(self, action, solved_hero_probs=None):
        """Apply one action by whoever is currently to act.

        `action` is a grid action (check/call/fold/bet_*/raise_*/allin) or a
        custom action 'bet_custom_<total>' / 'raise_custom_<total>' carrying an
        unrestricted raise-to chip total. A custom bet is mapped onto the trained
        grid (pseudo-harmonic translation): its pattern char is the nearest grid
        size, and a blended response for the bot is stashed in pending_translation.

        `solved_hero_probs` ({frozenset(hand): prob} or None): set by advance_bot_turns
        when a SUBGAME SOLVER deviated -- the per-hand probability of the played action
        under the SOLVED strategy. The bot's OWN range is then updated per-hand off the
        solved play instead of the blueprint model (continual re-solving 1a), so a
        downstream solve gets a consistent hero range. None -> the usual blueprint
        update (the bot played the blueprint, or this isn't a bot action)."""
        if self.data['status'] != 'in_hand':
            raise GameError("Hand is over.")
        d = self.data
        legal = self.legal_actions()
        player = self.current_player()
        custom = _is_custom(action)

        # -- legality --
        snapped_action = action
        translated = None
        base_pattern = d['bet_pattern']
        # Any aggression at the preflop cap (capped_pj) is the trained 5-bet jam 'a'.
        cap_jam = self._at_preflop_cap() and (
            custom or action == 'allin' or action.startswith(('bet_', 'raise_')))
        obs_legal = legal
        if self._at_preflop_cap():
            obs_legal = ['fold', 'call', 'allin'] if self._cap_jam_is_raise() else ['fold', 'call']
        if cap_jam:
            if custom:
                action = self._validate_custom(action, legal)
            elif action not in legal:
                raise GameError(f"Illegal action {action!r}; legal: {legal}")
            char = action_char('allin')
            snapped_action = 'allin'
        elif custom:
            action = self._validate_custom(action, legal)
            if action == 'allin':
                # A custom raise-to that meets/exceeds the stack normalizes to an
                # all-in. Its char is 'a' directly -- do NOT snap via nearest_char,
                # which (when the grid omits an 'a' edge) would mis-record the shove
                # as the nearest SIZED char ('l'/'o') and corrupt the info-set key
                # and the range-tracker observe.
                char = action_char('allin')
                snapped_action = 'allin'
            else:
                # This custom bet is SUB-stack (>= stack was normalized to 'allin'
                # above), so snap it onto the SIZED grid only -- excluding the all-in
                # edge prevents a near-shove from being mis-recorded as 'a' (BUG-016).
                grid = self._node_grid(legal, include_allin=False)
                if not grid:
                    # NO sized bet/raise is legal: each tier is either below the
                    # min-raise or costs more than the stack, so 'allin' is the only
                    # aggressive grid action. This is not only the ~<1 BB case: facing a
                    # big river bet, a raise can leave ~25% of the stack behind (BUG-036).
                    # There's no sized char to snap to, so the key records the all-in
                    # edge 'a' (the nearest trained action); the action log adds a
                    # 'verb' so the UI still shows the real bet/raise.
                    char = action_char('allin')
                    snapped_action = 'allin'
                else:
                    pot, to_call = self._current_pot(), (self._action_cost('call') if 'call' in legal else 0.0)
                    eff = translation.eff_fraction(self._action_cost(action), to_call, pot)
                    translated = translation.translate_bet(
                        eff, grid, zero_anchor=(d['street'] > 0 and to_call == 0
                                                and os.environ.get('ALLIN_SUBMINIMUM_ANCHOR') == '1'))
                    char = translation.nearest_char(eff, grid)
                    snapped_action = self._grid_action_for_char(char, legal)
        elif action not in legal:
            raise GameError(f"Illegal action {action!r}; legal: {legal}")
        else:
            char = action_char(action)

        cost = self._action_cost(action)

        # Range-tracker observes happen BEFORE the action is appended (they read
        # bet_pattern/board for the PRE-action node). A custom bet is observed
        # as its nearest grid action (the tracker models the opponent as the
        # blueprint, which only knows grid sizes; a far-off-grid bet then looks
        # improbable and correctly erodes confidence).
        #
        # Atomicity: do BOTH observes first (mutating local tracker copies), and
        # only write back to session.data once history.append/stack updates have
        # also succeeded. Without this, a failure in the bot-range observe
        # AFTER the opp-range writeback would leave session.data with opp_range
        # one step ahead of history (inconsistent restore on a retry / from_dict).
        new_opp_range = None
        new_bot_range = None
        if (player == d['human_seat'] and self.strategy_fn is not None
                and d.get('opp_range') is not None):
            tracker = self._load_range()
            street = d['street']
            board = d['community'][:_BOARD_COUNT[min(street, 3)]]
            # Off-grid human bet -> credit BOTH bracketing grid sizes (pseudo-harmonic blend) instead of
            # snapping to the single nearest one: a more faithful range update + less confidence erosion.
            obs_blend = ([(ga, w) for c, w in translated
                          if (ga := self._grid_action_for_char(c, legal)) is not None]
                         if translated and all(c is not None for c, _ in translated) else None)
            tracker.observe(self.strategy_fn, snapped_action, street, self._opp_position(),
                            d['bet_pattern'], obs_legal, board, blend=obs_blend,
                            spr=self._spr(), key_format=self.key_format,
                            tags=self._tags())
            new_opp_range = tracker.to_dict()
        if (player != d['human_seat'] and self.hero_strategy_fn is not None
                and d.get('bot_range') is not None):
            bt = self._load_bot_range()
            street = d['street']
            board = d['community'][:_BOARD_COUNT[min(street, 3)]]
            if solved_hero_probs is not None:
                # 1a: the bot played a SOLVED (deviating) strategy this street -> chain
                # its OWN range off the solved play, per hand (continual re-solving), so
                # the downstream river solve gets a consistent hero range.
                bt.observe_solved(solved_hero_probs)
                # 1b: a turn deviation means the river must honor the turn's promise.
                if d['street'] == 2:
                    d['turn_deviated'] = True
            else:
                # C1: the bot's OWN range is tracked under the BLUEPRINT (hero_strategy_fn), NOT
                # the (exploit-swapped) opponent model -- the bot plays the blueprint here, so its
                # self-belief must be modeled as such. (The pre-river tilt's tiny delta-capped
                # deviation is not separately recorded -- exact per-hand recording awaits the E5
                # range-vs-range solve, which produces per-hand probs natively.)
                hero_model = self.hero_strategy_fn
                pending = d.get('pending_translation')
                if pending and hasattr(hero_model, 'translated'):
                    original_model = hero_model
                    def hero_model(key, legal):
                        return original_model.translated(key, legal, pending['weights'])
                bt.observe(hero_model, snapped_action, street, self._bot_position(),
                           d['bet_pattern'], obs_legal, board, spr=self._spr(), key_format=self.key_format,
                           tags=self._tags())
            new_bot_range = bt.to_dict()

        # From here on every mutation is on session.data and is infallible
        # (pure list / arithmetic ops). The range writebacks come last so that
        # an earlier raise leaves session.data exactly as it was.
        d['history'].append(action)
        d['last_action_street'] = min(d['street'], 3)   # AIVAT: betting street of this action
        if action == 'fold':
            d['folder_seat'] = player
        d['bet_pattern'] += char
        d['street_patterns'][min(d['street'], 3)] = d['bet_pattern']
        if player == 0:
            d['p0_stack'] -= cost
        else:
            d['p1_stack'] -= cost
        if new_opp_range is not None:
            d['opp_range'] = new_opp_range
        if new_bot_range is not None:
            d['bot_range'] = new_bot_range
        entry = {
            'player': player,
            'street': _STREET_NAMES[min(d['street'], 3)],
            'action': (snapped_action if snapped_action not in ('check', 'call', 'fold')
                       else action) if (custom or cap_jam) else action,
            'chips': round(cost, 2),
        }
        # The logged action is the GRID action (replay.py rebuilds pattern chars from it),
        # so a sub-stack bet snapped to 'allin' (no sized tier legal, or the preflop cap
        # jam) stays 'allin' there. 'verb' tells the UI what the player actually did,
        # so it doesn't show "All-in" while chips remain behind (BUG-036).
        behind = d['p0_stack'] if player == 0 else d['p1_stack']
        if entry['action'] == 'allin' and behind > 1e-9:
            entry['verb'] = 'bet' if (d['street'] > 0 and action.startswith('bet_')) else 'raise'
        d['action_log'].append(entry)

        # An off-grid human bet leaves a blended response for the bot to consume
        # on its immediate next decision; any other action clears it.
        if custom and translated is not None and len(translated) > 1:
            d['pending_translation'] = {'base_pattern': base_pattern,
                                        'weights': [[c, w] for c, w in translated]}
        else:
            d.pop('pending_translation', None)

        self._settle()

    def _validate_custom(self, action, legal):
        """Validate a custom bet/raise against the node's bounds; normalise an
        at/above-stack request to 'allin'. Returns the action to apply."""
        bounds = self.custom_bounds()
        if bounds is None:
            raise GameError("No custom bet/raise is legal here.")
        lo, hi = bounds
        try:
            total = _custom_total(action)
        except ValueError:
            raise GameError(f"Malformed custom action {action!r}.")
        # NaN/inf pass every bound check below and would corrupt the stacks.
        if not math.isfinite(total):
            raise GameError(f"Custom amount must be finite: {action!r}.")
        is_raise = action.startswith('raise_')
        if total >= hi:                       # whole stack -> all-in
            # A full-stack shove is always a legal raise when aggression is open
            # (bounds is not None), even when the engine's legal list omits
            # 'allin' because every sized bet was still affordable.
            return 'allin'
        if total < lo - 1e-9:
            raise GameError(
                f"Custom amount {total:g} below minimum {lo:g} (chips).")
        return make_custom_action(is_raise, total)

    @staticmethod
    def _grid_action_for_char(char, legal):
        """The legal grid action whose pattern char is `char` (e.g. 'l' ->
        whichever of bet_large / raise_large is legal here). Used to summarise a
        custom bet as a real grid action for the range tracker."""
        if char == 'a' and 'allin' in legal:
            return 'allin'
        for a in legal:
            if a.startswith(('bet_', 'raise_')) and action_char(a) == char:
                return a
        return 'allin' if 'allin' in legal else legal[0]

    def _settle(self):
        """Resolve terminal nodes / advance streets until a player must act."""
        while True:
            d = self.data
            if self.game.is_terminal(d['history'], d['street']):
                self._resolve()
                return
            if self.legal_actions():
                return                       # waiting for a player
            self._advance_street()           # round complete, deal next street

    def _advance_street(self):
        d = self.data
        street, hist, pot = d['street'], d['history'], d['starting_pot']
        p0_inv, p1_inv = d['p0_invested'], d['p1_invested']

        current_pot = self.game.calculate_current_pot(pot, hist, street, p0_inv, p1_inv)
        p0_this = self.game.get_player_contribution_this_round(
            hist, street, pot, 0, p0_inv, p1_inv)
        p1_this = self.game.get_player_contribution_this_round(
            hist, street, pot, 1, p0_inv, p1_inv)

        d['p0_stack'] = STARTING_STACK - (p0_inv + p0_this)
        d['p1_stack'] = STARTING_STACK - (p1_inv + p1_this)
        d['street'] = street + 1
        d['starting_pot'] = current_pot
        d['p0_invested'] = p0_inv + p0_this
        d['p1_invested'] = p1_inv + p1_this
        d['history'] = []
        d['bet_pattern'] = ''

        # A chance control variate must use a range independent of the realized
        # river. Keep this separate from the solver's post-removal entry range.
        if d['street'] == 3:
            d['river_chance_opp'] = d.get('opp_range')

        # Newly-dealt board cards are now impossible for either player to hold.
        # reveal() is model-free, so it runs regardless of strategy_fn.
        board_now = d['community'][:_BOARD_COUNT[min(d['street'], 3)]]
        if d.get('opp_range') is not None:
            tracker = self._load_range()
            tracker.reveal(board_now)
            d['opp_range'] = tracker.to_dict()
        if d.get('bot_range') is not None:
            bt = self._load_bot_range()
            bt.reveal(board_now)
            d['bot_range'] = bt.to_dict()

        # Entering the turn / river: snapshot both beliefs (post card-removal, before
        # THIS street's betting) as the subgame solver's frozen inputs -- avoids
        # re-modelling the street's actions the live trackers will keep absorbing.
        if d['street'] == 2:
            d['turn_entry_opp'] = d.get('opp_range')
            d['turn_entry_bot'] = d.get('bot_range')
        if d['street'] == 3:
            d['river_entry_opp'] = d.get('opp_range')
            d['river_entry_bot'] = d.get('bot_range')

    def _resolve(self):
        d = self.data
        street = min(d['street'], 3)
        util_p0 = self.game.get_utility(
            d['p0_cards'], d['p1_cards'], d['community'], d['history'],
            street, d['starting_pot'], d['p0_invested'], d['p1_invested'])

        human_delta = util_p0 if d['human_seat'] == 0 else -util_p0
        d['human_net'] += human_delta
        final_pot = self.game.calculate_current_pot(
            d['starting_pot'], d['history'], street,
            d['p0_invested'], d['p1_invested'])

        folded = 'fold' in d['history']
        # All-in runs the board out; otherwise the board stops at this street.
        d['revealed_board'] = 5 if 'allin' in d['history'] else _BOARD_COUNT[street]

        if human_delta > 1e-9:
            winner = 'you'
        elif human_delta < -1e-9:
            winner = 'bot'
        else:
            winner = 'split'

        d['result'] = {
            'humanDelta': round(human_delta, 2),
            'winner': winner,
            'reason': 'fold' if folded else 'showdown',
            'finalPot': round(final_pot, 2),
        }
        d['status'] = 'hand_over'

    # ------------------------------------------------------------------
    # Info-set keys (for the bot, and for the optional "show blueprint" UI)
    # ------------------------------------------------------------------

    def info_set_key(self, player, pattern=None):
        """Blueprint info-set key for `player` at the current node. `pattern`
        overrides the live bet_pattern (used to build the bracketing keys for
        action translation)."""
        d = self.data
        cards = d['p0_cards'] if player == 0 else d['p1_cards']
        position = 'ip' if player == 0 else 'oop'
        street = d['street']
        pattern = d['bet_pattern'] if pattern is None else pattern

        # Built through keys.py (single source of truth) so the live play path
        # can never drift from the trainer / evaluation key format.
        if street == 0:
            return make_info_set_key(0, position, self.cards.get_bucket(cards, None),
                                     None, pattern)
        starting = self.cards.get_bucket(cards, None)
        board = d['community'][:_BOARD_COUNT[street]]
        strength = self.cards.get_bucket(cards, board)
        return make_info_set_key(street, position, starting, strength, pattern,
                                 spr=self._spr(), key_format=self.key_format,
                                 tags=self._tags())

    def bot_public_state(self):
        """State handed to BotStrategy.decide() for the player to act.

        Richer than the bucketed key: includes the acting player's own
        `hole_cards` (its own cards, never the opponent's), the live `opp_range`
        tracker, and `to_call` so a range-aware/solver strategy has everything it
        needs. The plain BlueprintStrategy ignores the extras."""
        d = self.data
        street = min(d['street'], 3)
        actor = self.current_player()
        legal = self.legal_actions()
        to_call = self._action_cost('call') if 'call' in legal else 0.0
        state = {
            'street': _STREET_NAMES[street],
            'pot': self.game.calculate_current_pot(
                d['starting_pot'], d['history'], d['street'],
                d['p0_invested'], d['p1_invested']),
            'community': d['community'][:_BOARD_COUNT[street]],
            'history': list(d['history']),
            'p0_stack': d['p0_stack'],
            'p1_stack': d['p1_stack'],
            'seat': actor,                       # the acting (bot) seat, every street
            'hole_cards': d['p0_cards'] if actor == 0 else d['p1_cards'],
            'to_call': to_call,
            # The SPR bucket of this street's keys (spr5 flop/turn; None otherwise), so a
            # strategy that builds its own keys (the exploit tilt) matches info_set_key.
            'spr': self._spr(),
            'key_format': self.key_format,
            'tags': self._tags(),
            # The street-start pot and the hand's preflop actions (history resets each
            # street): the context the V3.11 jam read looks up (SPR bucket, pot type).
            'street_pot': d['starting_pot'],
            'preflop_actions': [e['action'] for e in d['action_log']
                                if e.get('street') == 'preflop'],
            'opp_range': self._load_range(),
            # Phase 6: opaque per-player exploitation payload ({chardist, delta}) when the
            # transport sets session.exploit; the game core just passes it through, the bot
            # consumes it. None (the default) -> the bot plays the blueprint, unchanged.
            'exploit': getattr(self, 'exploit', None),
        }
        # On the RIVER, hand the subgame solver its inputs: the river-entry
        # snapshots of both ranges (frozen before river betting), the river-entry
        # pot + (equal) behind stacks, the bot's seat, and the realized river path.
        # opp_range is overridden with the snapshot so the solver does not see the
        # live tracker's river updates (which would double-model river actions).
        # Absent these keys (off-river, or no model), the solver falls back.
        if street == 3 and d.get('river_entry_bot') is not None:
            state['botSeat'] = actor
            state['riverEntryPot'] = d['starting_pot']
            state['riverEntryStacks'] = (STARTING_STACK - d['p0_invested'],
                                         STARTING_STACK - d['p1_invested'])
            state['hero_range'] = RangeTracker.from_dict(d['river_entry_bot'], self.cards)
            if d.get('river_entry_opp') is not None:
                state['opp_range'] = RangeTracker.from_dict(d['river_entry_opp'], self.cards)
            state['riverPath'] = self._river_path_specs()
            # 1b: did the turn solver deviate this hand? If so the river must clamp to
            # the turn's promise (gadget at the turn-solved reaches), not auto-exploit.
            state['turnDeviated'] = bool(d.get('turn_deviated'))
        # On the TURN, the same inputs for the depth-limited turn solver: turn-entry
        # pot + (equal) behind stacks, both frozen turn-entry ranges, and the realized
        # turn path. d['starting_pot'] / d['p0_invested'] are turn-entry values (this
        # street's bets live in d['history'], folded into invested only at the next
        # street), so they are the turn-ENTRY pot/stacks, not the mid-turn ones.
        # NOTE: INERT on the served path -- the turn solver is shelved/removed (river-only serving,
        # 2026-06-22). This turn-entry snapshot (d['turn_entry_*']) is kept wired only so a future
        # turn-solver revival (ROADMAP 5b, range-conditional CFV net) wouldn't need re-plumbing.
        # It goes under its OWN keys: overwriting 'opp_range' with it made the turn guards
        # (_facing_allin_guard, _facing_deep_raise_guard, the exploit tilt) judge a turn bet
        # or jam against a belief that had not seen it, at its pre-bet confidence.
        if street == 2 and d.get('turn_entry_bot') is not None:
            state['botSeat'] = actor
            state['turnEntryPot'] = d['starting_pot']
            state['turnEntryStacks'] = (STARTING_STACK - d['p0_invested'],
                                        STARTING_STACK - d['p1_invested'])
            state['turnEntryHeroRange'] = RangeTracker.from_dict(d['turn_entry_bot'], self.cards)
            if d.get('turn_entry_opp') is not None:
                state['turnEntryOppRange'] = RangeTracker.from_dict(d['turn_entry_opp'],
                                                                    self.cards)
            state['turnPath'] = self._turn_path_specs()

        # If the opponent just made an off-grid bet, hand the bot the bracketing
        # blueprint keys + pseudo-harmonic weights so it blends the responses to
        # the two adjacent grid sizes instead of snapping to one (action
        # translation). The plain BlueprintStrategy ignores this; the
        # ConfidenceAwareStrategy / a solver consume it.
        pend = d.get('pending_translation')
        if pend:
            state['translation'] = [
                (None if c is None else self.info_set_key(actor, pattern=pend['base_pattern'] + c), w)
                for c, w in pend['weights']]
        return state

    def describe_hand(self, cards, board):
        """
        Plain-English label for the made hand `cards` hold given `board`
        (both in engine SuitRank format). Preflop (no board) describes the
        two hole cards directly; phevaluator needs at least 5 cards.
        """
        if not board:
            # Use the SAME generic made-hand labels as postflop (a pocket pair is a
            # "Pair"; anything else is "High card") so preflop reads consistently
            # with the board streets, not "Ace-King suited high".
            label = 'pair' if cards[0][1] == cards[1][1] else 'high_card'
            return _HAND_TYPE_LABEL[label]
        hand_type, _ = self.evaluator.evaluate_hand_strength(cards, board)
        return _HAND_TYPE_LABEL[hand_type]

    # ------------------------------------------------------------------
    # Redacted view for the frontend
    # ------------------------------------------------------------------

    def public_view(self, debug=False):
        d = self.data
        human, bot = d['human_seat'], 1 - d['human_seat']
        hand_over = d['status'] == 'hand_over'
        street = min(d['street'], 3)

        board_n = d['revealed_board'] if hand_over else _BOARD_COUNT[street]
        human_cards = d['p0_cards'] if human == 0 else d['p1_cards']
        bot_cards = d['p0_cards'] if bot == 0 else d['p1_cards']
        human_stack = d['p0_stack'] if human == 0 else d['p1_stack']
        bot_stack = d['p0_stack'] if bot == 0 else d['p1_stack']

        # `pot` is the chips already gathered in the middle; `*_bet` is what
        # each player currently has wagered in front of them this street
        # (PokerNow-style). pot + both bets = total chips in play.
        if hand_over:
            pot = d['result']['finalPot']
            your_bet = bot_bet = 0.0
        else:
            grand_total = self.game.calculate_current_pot(
                d['starting_pot'], d['history'], d['street'],
                d['p0_invested'], d['p1_invested'])
            p0_bet = self.game.get_player_contribution_this_round(
                d['history'], d['street'], d['starting_pot'], 0,
                d['p0_invested'], d['p1_invested'])
            p1_bet = self.game.get_player_contribution_this_round(
                d['history'], d['street'], d['starting_pot'], 1,
                d['p0_invested'], d['p1_invested'])
            pot = grand_total - p0_bet - p1_bet
            your_bet = p0_bet if human == 0 else p1_bet
            bot_bet = p0_bet if bot == 0 else p1_bet

        to_act = None
        legal = []
        custom_bounds = None
        if d['status'] == 'in_hand':
            to_act = 'you' if self.is_human_turn() else 'bot'
            if to_act == 'you':
                cb = self.custom_bounds()
                if cb is not None:
                    # Min/max raise-to TOTAL, in BB, for the custom-amount box.
                    # Round the min UP and the max DOWN to the cent so the shown
                    # range stays strictly inside the engine's exact (unrounded)
                    # bounds -- otherwise a value the UI thinks is valid can fall a
                    # hair below the real min-raise and get rejected with a 400.
                    custom_bounds = {'minBb': math.ceil(cb[0] / BIG_BLIND * 100) / 100,
                                     'maxBb': math.floor(cb[1] / BIG_BLIND * 100) / 100}
                for action in self.legal_actions():
                    cost = self.game._action_cost(
                        action, d['street'], d['history'], d['starting_pot'],
                        self.current_player(), d['p0_invested'], d['p1_invested'])
                    legal.append({
                        'action': action,
                        'chips': round(cost, 2),
                        'bb': round(cost / BIG_BLIND, 2),
                    })

        action_log = [{
            'seat': 'you' if e['player'] == human else 'bot',
            'street': e['street'],
            'action': e['action'],
            'chips': e['chips'],
            **({'verb': e['verb']} if 'verb' in e else {}),
        } for e in d['action_log']]

        return {
            'sessionId': d['session_id'],
            'handNumber': d['hand_number'],
            'status': d['status'],
            'street': _STREET_NAMES[street],
            'yourSeat': 'button' if human == 0 else 'bigblind',
            'yourCards': to_display_list(human_cards),
            'yourHand': self.describe_hand(human_cards, d['community'][:board_n]),
            'botCards': to_display_list(bot_cards) if hand_over else None,
            # Bot's made-hand label, only once its cards are revealed at showdown.
            'botHand': (self.describe_hand(bot_cards, d['community'][:board_n])
                        if hand_over else None),
            # Made-hand labels against the FULL 5-card board, for the fold run-out
            # reveal ("what each player WOULD have had if the hand had run out").
            # Only when the hand is over; the UI shows them only after Reveal.
            'yourFullHand': (self.describe_hand(human_cards, d['community'])
                             if hand_over else None),
            'botFullHand': (self.describe_hand(bot_cards, d['community'])
                            if hand_over else None),
            'community': to_display_list(d['community'][:board_n]),
            # The full 5-card board, only once the hand is over. When a hand ends
            # by a fold before the river, the remaining community cards never came
            # out -- but they were dealt up front, so the UI can offer to reveal
            # "what would have run out". None during play (no peeking).
            'fullBoard': to_display_list(d['community']) if hand_over else None,
            'pot': round(pot, 2),
            # Grand total in the pot INCLUDING chips wagered this street (what the
            # players are contesting right now); `pot` excludes the live bets.
            'totalPot': round(d['result']['finalPot'] if hand_over
                              else grand_total, 2),
            'yourBet': round(your_bet, 2),
            'botBet': round(bot_bet, 2),
            'yourStack': round(human_stack, 2),
            'botStack': round(bot_stack, 2),
            'humanNet': round(d['human_net'], 2),
            'toAct': to_act,
            'legalActions': legal,
            # Min/max for the unrestricted custom-bet box (BB), or None when no
            # custom bet/raise is legal at this node.
            'customBounds': custom_bounds,
            'actionLog': action_log,
            'result': d['result'],
            # The private tracker removes the bot's hole cards, so even grouped it
            # reveals the bot's blockers (BUG-037). Show it once the hand is over
            # (botCards are revealed then) or with the debug overlay, whose botDebug
            # trace already exposes the bot's hand bucket mid-hand. The read is
            # only displayed behind the frontend's Debug toggle.
            **({'botRead': self.opponent_read(6)} if hand_over or debug else {}),
            # Per-decision bot trace for the optional debug overlay: the info-set
            # key the blueprint was queried with, its strategy there, and (river
            # solver only) the subgame-solve diagnostics. SPOILER: the info-set key
            # encodes the bot's card bucket, so the UI keeps this behind a toggle.
            'botDebug': d.get('bot_debug', []),
        }


def _json_safe(d):
    """Return a JSON-serializable view of a debug dict for the overlay (the response is jsonify'd).
    Drops any field whose VALUE isn't JSON-serializable -- e.g. the solver's INTERNAL
    {frozenset(hand): prob} 'heroRangeUpdate' (frozenset keys can't be JSON keys) -- rather than 500
    the whole response on one bad diagnostic. Keys are coerced to str. last_debug itself is untouched
    (advance_bot_turns still reads heroRangeUpdate off it directly to chain the bot's range). Non-dict
    input is returned if serializable, else a placeholder."""
    if not isinstance(d, dict):
        try:
            json.dumps(d)
            return d
        except (TypeError, ValueError):
            return '<unserializable>'
    out = {}
    for k, v in d.items():
        try:
            json.dumps(v)
            out[str(k)] = v
        except (TypeError, ValueError):
            continue                              # drop the non-serializable field, keep the rest
    return out


def _record_bot_debug(session, bot_strategy, public, key, legal, action):
    """Append one bot decision to session.data['bot_debug'] for the debug overlay:
    the info-set key, the blueprint's strategy at that key, the action chosen, and
    (river solver only) the solve diagnostics stashed on bot_strategy.last_debug.
    Best-effort -- a debug-capture failure must never disrupt the hand."""
    try:
        strategy = bot_strategy.explain(key, legal, public)
    except Exception:
        strategy = {}
    record = {
        'street': public.get('street'),
        'infoSetKey': key,
        'chosen': action,
        'strategy': {a: round(float(p), 4) for a, p in strategy.items()},  # SERVED (post-translation)
    }
    # Deep-jam translation visibility (correctness fix): if the RAW blueprint wanted to JAM ('allin')
    # but a standalone all-in wasn't legal (deep stack), the SERVED 'strategy' above had that mass
    # RE-TRANSLATED into sized bets. Surface the raw intent + the routing so the overlay isn't
    # misleading -- it previously looked like the blueprint was folding when it actually wanted to jam.
    try:
        db = getattr(bot_strategy, 'db', None)
        raw = db.get_average_strategy(key) if db is not None else None
        if raw:
            am = float(raw.get('allin', 0.0))
            if (am > 1e-9 and 'allin' not in legal
                    and os.environ.get('ALLIN_DEEP_JAM_ROUTING', '1') == '1'):
                tot = sum(max(0.0, float(v)) for v in raw.values()) or 1.0
                scheme = os.environ.get('ALLIN_DEEP_JAM_WEIGHT', 'medium')
                if scheme not in ('medium', 'top', 'small'):
                    scheme = 'medium'                 # report the RESOLVED scheme, not a bad env value
                record['rawBlueprint'] = {a: round(max(0.0, float(v)) / tot, 4) for a, v in raw.items()}
                record['deepJamRoute'] = {'allinPct': round(100.0 * am / tot, 1), 'scheme': scheme}
    except Exception:
        pass
    solver = getattr(bot_strategy, 'last_debug', None)
    if solver is not None:
        record['solver'] = _json_safe(solver)
    session.data.setdefault('bot_debug', []).append(record)


def advance_bot_turns(session, bot_strategy, stop_on_new_card=False):
    """Apply bot actions until it is the human's turn or the hand ends.

    stop_on_new_card: when True, pause and return as soon as a bot action has dealt
    a new community card (the street advanced) and it is STILL the bot's turn, so
    the caller can render the freshly-dealt board before the bot's (possibly slow,
    e.g. river-solve) decision on that new street. Without this, a single call that
    e.g. closes the turn (bot's call) and then opens the river (bot is OOP) would
    deal AND solve the river before returning -- the human would stare at the old
    board through the whole solve, then see the river and the bot's action appear
    together. The caller resumes by calling again (the next call sees the card
    already dealt and lets the bot act); the frontend's bot-turn loop does exactly
    that. /bot-action uses this; /new and /next-hand resolve fully (no river solve
    is reachable before the human has acted)."""
    guard = 0
    start_street = session.data['street']
    while (session.data['status'] == 'in_hand'
           and not session.is_human_turn()):
        # A new board card was dealt since entry and the bot is still to act: hand
        # control back so the client shows the card before the next bot decision.
        if stop_on_new_card and session.data['street'] != start_street:
            return
        bot = session.current_player()
        key = session.info_set_key(bot)
        legal = session.legal_actions()
        public = session.bot_public_state()
        action = bot_strategy.decide(key, legal, public)
        try:
            _record_bot_debug(session, bot_strategy, public, key, legal, action)
        except Exception:
            pass                                      # debug capture must never disrupt a hand
        # 1a: if a subgame solver DEVIATED, it exposes the solved per-hand probability of
        # the played action; thread it so the bot's own range chains off the SOLVED play
        # (continual re-solving). Absent -> blueprint range update inside apply_action.
        hero_update = (getattr(bot_strategy, 'last_debug', None) or {}).get('heroRangeUpdate')
        try:
            session.apply_action(action, solved_hero_probs=hero_update)
        except GameError as bot_err:
            # A borderline solver custom size the engine rejected at the margin
            # must never crash a hand -- fall back to a safe legal action. Logged
            # so the silent-fallback path is debuggable when users report "the
            # bot did something weird" (previously this was a black hole).
            legal = session.legal_actions()
            if not legal:
                _LOG.warning(
                    "bot action %r rejected and no legal fallback (session=%s, "
                    "street=%s); ending hand. error=%s",
                    action, session.data.get('session_id'),
                    session.data.get('street'), bot_err)
                break                       # nothing legal -> let _settle/guard end it
            safe = next((a for a in ('check', 'call', 'fold') if a in legal), legal[0])
            _LOG.warning(
                "bot action %r rejected (session=%s, street=%s); falling back to %r. error=%s",
                action, session.data.get('session_id'),
                session.data.get('street'), safe, bot_err)
            try:
                session.apply_action(safe)
            except GameError as safe_err:
                _LOG.warning(
                    "safe fallback %r also rejected (session=%s, street=%s); bailing. error=%s",
                    safe, session.data.get('session_id'),
                    session.data.get('street'), safe_err)
                break                       # even the fallback is illegal -> bail safely
        guard += 1
        if guard > 64:
            raise GameError("Bot turn loop did not terminate.")
