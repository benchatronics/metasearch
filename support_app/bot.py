# support_app/bot.py
from __future__ import annotations
import os
from typing import Tuple, Dict, Any

BOT_ENABLED = os.getenv("BOT_ENABLED", "true").lower() == "true"
BOT_NAME = "Orbitpedia Assistant"

# ===== Messages (exactly as requested) =====
DEFAULT_GREET = (
    "Hello! I'm the Orbitpedia Assistant. How can I help you?\n"
    "If you would prefer to speak to a human agent at any point, click on 'Talk to a human' and an agent will join you."
)

QUEUE_NOTICE = (
    "Noted ✅ - Please wait while a support agent joins the chat. "
    "Alternatively, you can continue chatting here and I will keep recording your details."
)

def initial_greeting() -> str:
    """Send once when the chat starts."""
    return DEFAULT_GREET

def _should_send_queue_notice(ctx: Dict[str, Any] | None) -> bool:
    """
    We only send the queue notice ONCE and only if a human hasn't joined/been requested yet.
    Expected context keys (set by your server/widget if available):
      - status: 'open' | 'waiting_agent' | 'agent_joined' | 'resolved' | 'closed' | ...
      - agent_requested: bool
      - agent_joined: bool
      - sent_queue_notice: bool   # Your code can persist this per-session to avoid repeats
    """
    if not ctx:
        return True  # default to sending once if no context present

    status = str(ctx.get("status") or "").lower()
    if status in {"agent_joined", "resolved", "closed"}:
        return False
    if ctx.get("agent_joined") is True:
        return False
    if ctx.get("agent_requested") is True:
        # If your UI disables the button after first tap, you may choose to NOT send this anymore.
        # Return False to avoid any further prompts.
        return False
    if ctx.get("sent_queue_notice") is True:
        return False
    return True

def answer(user_text: str, context: Dict[str, Any] | None = None) -> Tuple[str, bool]:
    """
    Minimal bot behavior:
      - If enabled and appropriate, send the single queue notice ONCE.
      - Otherwise, say nothing (empty string) and leave to human/agent.
    Returns: (reply_text, solved_bool)
    """
    if not BOT_ENABLED:
        return ("", False)

    if _should_send_queue_notice(context):
        # Caller can mark sent_queue_notice=True in session after using this once.
        return (QUEUE_NOTICE, False)

    # No further bot chatter.
    return ("", False)
