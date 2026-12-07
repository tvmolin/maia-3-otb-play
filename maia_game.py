import logging
import math
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event, Lock, RLock

import chess
import chess.engine
import chess.pgn


MIN_THINK_SECONDS = 10.0
MAX_THINK_SECONDS = 30.0
OPENING_FULL_MOVES = 5
OPENING_MIN_THINK_SECONDS = 1.0
OPENING_MAX_THINK_SECONDS = 5.0
HELP_TEXT = (
    "Commands:\n"
    "  help          Show this command list\n"
    "  undo          Take back the last turn\n"
    "  resign        Resign the game (alias: concede)\n"
    "  q             Quit the game (aliases: quit, exit)\n"
    "  go            Skip Maia's remaining think delay (during her turn)\n"
    "\nYou can enter moves in SAN (e.g. e4) or UCI (e.g. e2e4) notation."
)


@dataclass(frozen=True)
class MaiaTurn:
    move: chess.Move
    san: str
    uncertainty: float
    think_seconds: float


def create_engine(maia_elo, player_elo, temperature=0.8, top_p=0.95):
    engine = chess.engine.SimpleEngine.popen_uci(
        [
            sys.executable,
            "-m",
            "maia3.uci",
            "--model",
            "maia3-79m",
            "--elo",
            str(maia_elo),
            "--temperature",
            str(temperature),
            "--top-p",
            str(top_p),
            "--use-uci-history",
            "--seed",
            str(secrets.randbits(32)),
            "--local-files-only",
        ],
        cwd=Path(__file__).resolve().parent,
    )
    try:
        engine.configure({"SelfElo": maia_elo, "OppoElo": player_elo})
        engine.ping()
    except Exception:
        engine.quit()
        raise
    return engine


def format_move_list(board):
    replay = board.root()
    moves = []
    for move in board.move_stack:
        if replay.turn == chess.WHITE:
            moves.append(f"{replay.fullmove_number}.")
        moves.append(replay.san(move))
        replay.push(move)
    return " ".join(moves) if moves else "(no moves yet)"


def format_elapsed_time(seconds):
    centiseconds = max(0, round(seconds * 100))
    hours, remainder = divmod(centiseconds, 360_000)
    minutes, remainder = divmod(remainder, 6_000)
    whole_seconds, centiseconds = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{whole_seconds:02d}.{centiseconds:02d}"


def build_pgn(
    board,
    player_color,
    player_name,
    player_elo,
    maia_name,
    maia_elo,
    result,
    move_times=None,
    clock_base_seconds=None,
    clock_increment_seconds=0,
    clock_start_ply=0,
):
    game = chess.pgn.Game.from_board(board)
    game.headers["Event"] = "OTB Maia game"
    game.headers["Date"] = datetime.now().strftime("%Y.%m.%d")
    game.headers["White"] = player_name if player_color == chess.WHITE else maia_name
    game.headers["Black"] = maia_name if player_color == chess.WHITE else player_name
    game.headers["WhiteElo"] = str(player_elo if player_color == chess.WHITE else maia_elo)
    game.headers["BlackElo"] = str(maia_elo if player_color == chess.WHITE else player_elo)
    game.headers["Result"] = result
    if move_times is not None:
        nodes = list(game.mainline())
        if clock_base_seconds is None:
            for node, elapsed in zip(nodes, move_times):
                if elapsed is not None:
                    node.comment = f"[%emt {format_elapsed_time(elapsed)}]"
        else:
            game.headers["TimeControl"] = (
                f"{clock_base_seconds}+{clock_increment_seconds}"
            )
            remaining = {
                chess.WHITE: float(clock_base_seconds),
                chess.BLACK: float(clock_base_seconds),
            }
            clock_known = {chess.WHITE: True, chess.BLACK: True}
            for ply, (node, elapsed) in enumerate(zip(nodes, move_times)):
                if ply < clock_start_ply:
                    continue
                mover = node.parent.board().turn
                if elapsed is None:
                    clock_known[mover] = False
                elif clock_known[mover]:
                    remaining[mover] = max(
                        0.0,
                        remaining[mover] - elapsed + clock_increment_seconds,
                    )
                    node.comment = f"[%clk {format_elapsed_time(remaining[mover])}]"
    exporter = chess.pgn.StringExporter(headers=True, variations=False, comments=True)
    return game.accept(exporter)


def save_pgn(pgn_text):
    games_dir = Path(__file__).resolve().parent / "games"
    games_dir.mkdir(exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = games_dir / f"maia-game-{timestamp}.pgn"
    suffix = 1
    while path.exists():
        path = games_dir / f"maia-game-{timestamp}-{suffix}.pgn"
        suffix += 1
    path.write_text(pgn_text + "\n", encoding="utf-8")
    return path


class GameSession:
    def __init__(
        self,
        engine,
        player_color=chess.WHITE,
        player_name="Devonty",
        player_elo=760,
        maia_elo=800,
        temperature=0.8,
        board=None,
        started=True,
        lichess_importer=None,
    ):
        self.engine = engine
        self.board = board if board is not None else chess.Board()
        self.move_times = [None] * len(self.board.move_stack)
        self.player_color = player_color
        self.player_name = player_name
        self.player_elo = player_elo
        self.maia_elo = maia_elo
        self.temperature = temperature
        self.maia_name = f"Maia {maia_elo}"
        self._pending_maia_elo = maia_elo
        self._pending_player_elo = player_elo
        self.history = []
        self.lock = RLock()
        self.started = started
        self.quit_requested = False
        self.final_result = None
        self.saved_pgn_path = None
        self.saved_pgn_text = None
        self.lichess_importer = lichess_importer
        self.clock_base_seconds = None
        self.clock_increment_seconds = 0
        self.clock_start_ply = 0
        self._think_skip = Event()
        self._think_state_lock = Lock()
        self._maia_turn_active = False

    @property
    def is_game_over(self):
        return self.outcome is not None or self.final_result is not None

    @property
    def outcome(self):
        outcome = self.board.outcome()
        if outcome is not None:
            return outcome
        if self.board.is_fifty_moves():
            return chess.Outcome(chess.Termination.FIFTY_MOVES, None)
        if self.board.is_repetition(3):
            return chess.Outcome(chess.Termination.THREEFOLD_REPETITION, None)
        return None

    @property
    def result(self):
        return self.final_result or (self.outcome.result() if self.outcome else "*")

    @property
    def is_thinking(self):
        with self._think_state_lock:
            return self._maia_turn_active

    @property
    def player_color_name(self):
        return "white" if self.player_color == chess.WHITE else "black"

    def start(
        self,
        player_color,
        maia_elo=None,
        player_elo=None,
        temperature=None,
        engine_maia_elo=None,
        engine_player_elo=None,
    ):
        with self.lock:
            if self.started:
                if self.player_color == player_color:
                    return False
                raise ValueError("This game has already started.")
            if player_color not in (chess.WHITE, chess.BLACK):
                raise ValueError("Choose White or Black.")
            maia_elo = self._pending_maia_elo if maia_elo is None else maia_elo
            player_elo = self._pending_player_elo if player_elo is None else player_elo
            engine_maia_elo = maia_elo if engine_maia_elo is None else engine_maia_elo
            engine_player_elo = (
                player_elo if engine_player_elo is None else engine_player_elo
            )
            self.validate_elos(maia_elo, player_elo)
            self.validate_elos(engine_maia_elo, player_elo)
            self.validate_elos(engine_player_elo, player_elo)
            if temperature is not None and (
                isinstance(temperature, bool)
                or not isinstance(temperature, (int, float))
                or not math.isfinite(temperature)
                or temperature < 0
            ):
                raise ValueError("Temperature must be a non-negative number.")
            options = {"SelfElo": engine_maia_elo, "OppoElo": engine_player_elo}
            if temperature is not None and temperature != self.temperature:
                options["Temperature"] = str(temperature)
            if options:
                self.engine.configure(options)
            self.maia_elo = maia_elo
            self.player_elo = player_elo
            if temperature is not None:
                self.temperature = temperature
            self.maia_name = f"Maia {self.maia_elo}"
            self._pending_maia_elo = maia_elo
            self._pending_player_elo = player_elo
            self.player_color = player_color
            self.started = True
            return True

    @staticmethod
    def validate_elos(maia_elo, player_elo):
        if (
            isinstance(maia_elo, bool)
            or not isinstance(maia_elo, int)
            or not 0 <= maia_elo <= 5000
        ):
            raise ValueError("Maia Elo must be a whole number between 0 and 5000.")
        if (
            isinstance(player_elo, bool)
            or not isinstance(player_elo, int)
            or not 0 <= player_elo <= 5000
        ):
            raise ValueError("Your Elo must be a whole number between 0 and 5000.")

    def cancel_start(self):
        with self.lock:
            if self.history or self.board.move_stack:
                raise RuntimeError("Cannot cancel a game after moves have started.")
            self.started = False
            self.player_color = chess.WHITE

    def finish_on_time(self, loser_color):
        with self.lock:
            if self.is_game_over:
                return
            winner_color = not loser_color
            if self.board.has_insufficient_material(winner_color):
                self.final_result = "1/2-1/2"
            else:
                self.final_result = "1-0" if winner_color == chess.WHITE else "0-1"

    def reset(self):
        with self.lock:
            with self._think_state_lock:
                if self._maia_turn_active:
                    raise ValueError(
                        "Maia is thinking; wait for her move or use 'go' first."
                    )
                self._think_skip.clear()
                self.board = chess.Board()
                self.move_times.clear()
                self.history.clear()
                self.player_color = chess.WHITE
                self.started = False
                self.quit_requested = False
                self.final_result = None
                self.saved_pgn_path = None
                self.saved_pgn_text = None
                self.clock_base_seconds = None
                self.clock_increment_seconds = 0
                self.clock_start_ply = 0

    def configure_clock(self, base_seconds, increment_seconds):
        if (
            isinstance(base_seconds, bool)
            or not isinstance(base_seconds, int)
            or base_seconds <= 0
            or isinstance(increment_seconds, bool)
            or not isinstance(increment_seconds, int)
            or increment_seconds < 0
        ):
            raise ValueError("Clock time must be positive with a non-negative increment.")
        with self.lock:
            self.clock_base_seconds = base_seconds
            self.clock_increment_seconds = increment_seconds
            self.clock_start_ply = len(self.board.move_stack)

    def save_pgn_file(self):
        with self.lock:
            if not self.started or not self.is_game_over:
                raise ValueError("Only completed games can be saved as PGNs.")
            if self.saved_pgn_path is None:
                self.saved_pgn_text = self.build_pgn(self.result)
                self.saved_pgn_path = save_pgn(self.saved_pgn_text)
                if self.lichess_importer is not None:
                    try:
                        self.lichess_importer.enqueue(self.saved_pgn_path)
                    except (OSError, ValueError, RuntimeError):
                        logging.getLogger(__name__).exception(
                            "Could not queue the saved game for Lichess import."
                        )
            return self.saved_pgn_path

    def handle_player_command(self, text):
        command = text.strip()
        normalized = command.lower()
        if normalized == "help":
            return {"action": "help", "message": HELP_TEXT}
        if normalized == "go":
            if self.skip_maia_think():
                return {"action": "go", "message": "Skipping the remaining think time."}
            raise ValueError("Maia is not thinking.")

        with self._think_state_lock:
            if self._maia_turn_active:
                raise ValueError("Maia is thinking; use 'go' to play her move now.")

        with self.lock:
            if not self.started:
                raise ValueError("Choose a color and start the game first.")
            if self.is_game_over:
                raise ValueError("This game is over.")
            if self.quit_requested:
                raise ValueError("This game has been quit.")
            if normalized in ("q", "quit", "exit"):
                self.quit_requested = True
                return {"action": "quit", "message": "Game quit."}
            if normalized in ("resign", "concede"):
                self.final_result = "0-1" if self.player_color == chess.WHITE else "1-0"
                return {
                    "action": "resign",
                    "message": f"You resigned. Maia wins ({self.final_result}).",
                }
            if normalized == "undo":
                removed = self.undo_last_turn()
                if removed == 0:
                    return {"action": "undo", "message": "There are no moves to undo."}
                return {
                    "action": "undo",
                    "message": f"Undid {removed} half-move(s).",
                }
            san = self.apply_player_move(command)
            return {"action": "move", "message": san, "san": san}

    def begin_maia_turn(self):
        with self._think_state_lock:
            if self._maia_turn_active:
                raise ValueError("Maia is already thinking.")
            self._think_skip.clear()
            self._maia_turn_active = True

    def skip_maia_think(self):
        with self._think_state_lock:
            if not self._maia_turn_active:
                return False
            self._think_skip.set()
            return True

    def apply_player_move(self, text):
        with self.lock:
            if not self.started:
                raise ValueError("Choose a color and start the game first.")
            if self.is_game_over:
                raise ValueError("This game is over.")
            if self.quit_requested:
                raise ValueError("This game has been quit.")
            if self.board.turn != self.player_color:
                raise ValueError("It is Maia's turn.")

            try:
                move = self.board.parse_san(text)
            except ValueError as san_error:
                try:
                    move = self.board.parse_uci(text)
                except ValueError:
                    raise san_error from None

            san = self.board.san(move)
            self.board.push(move)
            self.history.append({"role": "You", "text": san})
            return san

    def choose_maia_move(self, *, already_thinking=False):
        with self.lock:
            if not self.started:
                raise ValueError("Choose a color and start the game first.")
            if self.is_game_over:
                raise ValueError("This game is over.")
            if self.board.turn == self.player_color:
                raise ValueError("It is your turn.")

            if not already_thinking:
                self.begin_maia_turn()
            elif not self.is_thinking:
                raise ValueError("Maia is not thinking.")
            board = self.board.copy()
        try:
            move_started = time.perf_counter()
            result = self.engine.play(
                board,
                chess.engine.Limit(nodes=1),
                info=chess.engine.INFO_ALL,
            )
            inference_seconds = time.perf_counter() - move_started

            info = result.info.get("string", "").split()
            if len(info) != 2 or info[0] != "policy_entropy":
                raise RuntimeError("Maia did not report move-policy uncertainty.")
            uncertainty = float(info[1])
            if not math.isfinite(uncertainty):
                raise RuntimeError(f"Invalid Maia policy uncertainty: {uncertainty}")
            uncertainty = min(1.0, max(0.0, uncertainty))

            opening = board.fullmove_number <= OPENING_FULL_MOVES
            min_think = OPENING_MIN_THINK_SECONDS if opening else MIN_THINK_SECONDS
            max_think = MAX_THINK_SECONDS
            if opening:
                max_think = OPENING_MAX_THINK_SECONDS
            target_seconds = min_think + uncertainty * (max_think - min_think)
            think_seconds = max(0.0, target_seconds - inference_seconds)

            move = result.move
            if move is None or not board.is_legal(move):
                raise RuntimeError("Maia returned an invalid move.")
            return MaiaTurn(
                move=move,
                san=board.san(move),
                uncertainty=uncertainty,
                think_seconds=think_seconds,
            )
        except Exception:
            if not already_thinking:
                self.finish_maia_think()
            raise

    def wait_for_maia_think(self, seconds):
        self._think_skip.wait(seconds)

    def finish_maia_think(self):
        with self._think_state_lock:
            self._maia_turn_active = False
            self._think_skip.clear()

    def play_maia_move(self, turn):
        with self.lock:
            try:
                if self.is_game_over:
                    raise ValueError("This game is over.")
                if self.board.turn == self.player_color:
                    raise ValueError("It is your turn.")
                if not self.board.is_legal(turn.move):
                    raise ValueError("Maia's move is no longer legal.")

                self.board.push(turn.move)
                self.history.append({"role": "Engine", "text": turn.san})
                return turn.san
            finally:
                self.finish_maia_think()

    def undo_plies(self, count):
        with self.lock:
            removed = min(count, len(self.board.move_stack))
            for _ in range(removed):
                self.board.pop()
                if self.history:
                    self.history.pop()
            if removed:
                del self.move_times[-removed:]
            return removed

    def undo_last_turn(self):
        with self.lock:
            if not self.board.move_stack:
                return 0
            plies = min(2, len(self.board.move_stack))
            if self.board.turn != self.player_color:
                plies = 1
            return self.undo_plies(plies)

    def build_pgn(self, result):
        return build_pgn(
            self.board,
            self.player_color,
            self.player_name,
            self.player_elo,
            self.maia_name,
            self.maia_elo,
            result,
            self.move_times,
            self.clock_base_seconds,
            self.clock_increment_seconds,
            self.clock_start_ply,
        )
