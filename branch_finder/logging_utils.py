"""Local JSON-lines diagnostics for model responses and executed SQL."""
import json
import logging
import traceback
from contextvars import ContextVar
from functools import wraps
from uuid import uuid4
from logging.handlers import RotatingFileHandler
from pathlib import Path
from datetime import datetime, timezone


LOG_PATH = Path(__file__).resolve().parents[1] / "logs" / "branch_finder.jsonl"
logger = logging.getLogger("branch_finder.diagnostics")
logger.setLevel(logging.INFO)
logger.propagate = False
turn_id = ContextVar("branch_finder_turn_id", default=None)


def trace_turn(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        token = turn_id.set(uuid4().hex)
        try:
            log_event("turn_started", question=kwargs.get("question", args[1] if len(args) > 1 else None),
                      retry=kwargs.get("retry", False), more=kwargs.get("more", False))
            reply = function(*args, **kwargs)
            log_event("turn_finished", status=reply.get("status"), message=reply.get("content"))
            return reply
        except Exception:
            log_event("turn_error", traceback=traceback.format_exc())
            raise
        finally:
            turn_id.reset(token)
    return wrapped


def log_event(event: str, **fields):
    # Logging failures must not prevent a question or database query from working.
    try:
        if not any(isinstance(handler, RotatingFileHandler) for handler in logger.handlers):
            LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            handler = RotatingFileHandler(LOG_PATH, maxBytes=5_000_000, backupCount=3,
                                          encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(handler)
        root = LOG_PATH.parents[1]
        stack = [{"file": str(Path(frame.filename).relative_to(root)),
                  "line": frame.lineno, "function": frame.name}
                 for frame in traceback.extract_stack()[:-1]
                 if Path(frame.filename).is_relative_to(root)
                 and frame.filename != __file__ and ".venv" not in Path(frame.filename).parts]
        logger.info(json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(),
                                "turn_id": turn_id.get(), "event": event,
                                "stack": stack, **fields}, ensure_ascii=False, default=str))
    except OSError:
        logging.getLogger(__name__).warning("Unable to write diagnostics log", exc_info=True)
