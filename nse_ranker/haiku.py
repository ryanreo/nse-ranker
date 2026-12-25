"""Compatibility shim: all AI calls now route to Gemini via `nse_ranker.llm`.

Kept only so any external script importing `nse_ranker.haiku` keeps working without Claude.
"""
from .llm import AIError as HaikuError, TIMEOUT, ask, for_task, model_summary, resolve_route

__all__ = ["HaikuError", "TIMEOUT", "ask", "for_task", "model_summary", "resolve_route"]
