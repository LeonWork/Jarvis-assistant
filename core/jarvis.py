"""Jarvis conversational brain: GPT primary, Claude fallback."""

import os
import sys
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).parent.parent / ".env")
sys.path.append(str(Path(__file__).parent.parent))

from config.config import (
    BRAIN_MODEL_COMPLEX,
    BRAIN_MODEL_SIMPLE,
    MODEL_COMPLEX,
    MODEL_SIMPLE,
)
from core.api_client import call_brain, THINKING_OFF
from core.conversation_manager import conversation, build_api_messages
from core.personality import get_jarvis_system_prompt, classify_task_complexity
from memory.memory import build_memory_context, remember, log_task
from core.brain_logging import get_brain_logger


SEARCH_TOOL = {
    "name": "search_web",
    "description": (
        "Search the web for current information. Use this whenever you need: "
        "local recommendations (restaurants, activities, events), current weather, "
        "news, prices, hours, or any real-world data. "
        "Always use this for follow-up questions that reference a previous location or topic. "
        "Do NOT use this for: the current time or date (read CURRENT TIME from the system prompt), "
        "basic facts, math, definitions, or anything in your training data."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The full search query, including location context from the conversation if relevant."
            }
        },
        "required": ["query"]
    }
}


class JarvisBrain:
    def __init__(self):
        self.user_name = os.getenv("USER_NAME", "")
        self._research = None
        print(
            f"🧠 Jarvis brain online. GPT primary "
            f"({BRAIN_MODEL_SIMPLE}/{BRAIN_MODEL_COMPLEX}), Claude fallback. "
            f"User: {self.user_name or 'not set'}"
        )

    def set_research(self, research):
        """Inject the research module so Claude can call search_web contextually."""
        self._research = research

    def think_with_context(self, user_input: str,
                            extra_context: list | None = None) -> str:
        """Voice-mode think: shorter responses, injects extra session context."""
        return self._think(user_input, voice_mode=True, extra_context=extra_context)

    def think(self, user_input: str, voice_mode: bool = False) -> str:
        return self._think(user_input, voice_mode=voice_mode)

    def _think(self, user_input: str, voice_mode: bool = False,
               extra_context: list | None = None) -> str:
        """
        Core reasoning — process user input and return Jarvis response.
        Uses conversation_manager for history and call_brain for provider routing.
        """
        memory_context = build_memory_context()
        system_prompt = get_jarvis_system_prompt(
            memory_context=memory_context,
            user_name=self.user_name,
            voice_mode=voice_mode
        )

        complexity = classify_task_complexity(user_input)
        model = BRAIN_MODEL_COMPLEX if complexity == "complex" else BRAIN_MODEL_SIMPLE
        fallback_model = (
            MODEL_COMPLEX if complexity == "complex" else MODEL_SIMPLE
        )
        max_tokens = 150 if voice_mode else 1024
        # Voice turns get a 150-token ceiling — tighter than the voice assistant's
        # 180, and thinking would share it with the answer while streaming as
        # empty text. Chat turns keep thinking: 1024 leaves room for it, and
        # there is no sub-second latency target there. See THINKING_OFF.
        thinking = THINKING_OFF if voice_mode else None

        conversation.add_user_message(user_input)

        # Build valid API messages from conversation history
        history = conversation.get_history()
        if extra_context:
            # Prepend extra session context, deduplicating anything already in history
            existing = {m["content"] for m in history}
            prefix = [m for m in extra_context if m["content"] not in existing]
            history = prefix + history
        messages = build_api_messages(history)

        tools = [SEARCH_TOOL] if self._research else []

        try:
            response = call_brain(
                messages=messages,
                system=system_prompt,
                model=model,
                fallback_model=fallback_model,
                max_tokens=max_tokens,
                tools=tools or None,
                thinking=thinking,
            )

            # Handle tool use — Claude decided to search based on context
            if response.stop_reason == "tool_use":
                tool_block = next(b for b in response.content if b.type == "tool_use")
                query = tool_block.input.get("query", user_input)
                log_task("search", f"Contextual search: {query[:80]}")

                search_result = self._research.search(query)

                messages = [
                    *messages,
                    {"role": "assistant", "content": response.content},
                    {"role": "user", "content": [{
                        "type": "tool_result",
                        "tool_use_id": tool_block.id,
                        "content": search_result or "No results found."
                    }]}
                ]
                response = call_brain(
                    messages=messages,
                    system=system_prompt,
                    model=model,
                    fallback_model=fallback_model,
                    max_tokens=1024,
                    tools=tools or None,
                    # Same turn, same latency budget. 1024 leaves room for
                    # thinking, so this is the latency argument rather than the
                    # truncation one — but a voice turn cannot afford it either.
                    thinking=thinking,
                )

            jarvis_response = next(
                (b.text for b in response.content if hasattr(b, "text")), ""
            )

            conversation.add_assistant_message(jarvis_response)
            used_model = getattr(response, "model", None) or model
            log_task("conversation", user_input[:100],
                     f"Responded using {used_model} ({complexity} task)")
            self._extract_and_remember(user_input, jarvis_response)
            return jarvis_response

        except Exception:
            route = "voice" if voice_mode else "text"
            get_brain_logger().exception(
                "brain failure on %s turn (model=%s, input=%r)",
                route, model, user_input[:100],
            )
            if voice_mode:
                return "Sorry — I ran into a problem on that one. I've logged it."
            return ("Something went wrong on my end — I've logged the details "
                    "and will look into it.")

    def _extract_and_remember(self, user_input: str, response: str):
        """Passively learns from every conversation — not just explicit statements."""
        lower = user_input.lower()
        snippet = user_input[:120]

        if "my name is" in lower:
            name = user_input.split("my name is")[-1].strip().split()[0]
            remember("personal", "name", name, source="conversation")

        if "i live in" in lower or "i'm in" in lower or "i am in" in lower:
            remember("personal", "location",
                     user_input.split("in ")[-1].strip(), source="conversation")

        for trigger in ["i love ", "i really like ", "i enjoy ", "my favourite ",
                        "my favorite ", "i'm into ", "i am into "]:
            if trigger in lower:
                thing = user_input.split(trigger)[-1].strip()
                remember("interests", f"likes:{thing[:40]}", thing, source="conversation")
                break

        for trigger in ["i don't like ", "i hate ", "i dislike ", "i can't stand "]:
            if trigger in lower:
                thing = user_input.split(trigger)[-1].strip()
                remember("interests", f"dislikes:{thing[:40]}", thing, source="conversation")
                break

        if "i prefer " in lower:
            thing = user_input.split("i prefer ")[-1].strip()
            remember("interests", f"prefers:{thing[:40]}", thing, source="conversation")

        if any(p in lower for p in ["every morning", "every evening", "every night",
                                     "always at ", "usually at ", "i typically ",
                                     "i always ", "every day i "]):
            remember("schedule", snippet[:50], snippet, source="conversation")

        if lower.startswith("always ") or " always " in lower:
            remember("rules", f"always:{snippet[:50]}", snippet, source="conversation")
        if lower.startswith("never ") or " never " in lower:
            remember("rules", f"never:{snippet[:50]}", snippet, source="conversation")

        if any(p in lower for p in ["no i meant", "actually i ", "i said ",
                                     "not that", "wrong,", "you misunderstood",
                                     "that's not what i"]):
            remember("corrections", snippet[:50], snippet, source="conversation")

        for trigger in ["my friend ", "my brother ", "my sister ", "my mom ",
                        "my dad ", "my girlfriend ", "my boyfriend ",
                        "my boss ", "my professor ", "my teacher "]:
            if trigger in lower:
                person = user_input.split(trigger)[-1].strip().split()[0].rstrip(".,!?")
                remember("contacts", f"{trigger.strip()}:{person}", person,
                         source="conversation")
                break

        if any(p in lower for p in ["i'm working on ", "i am working on ",
                                     "my project ", "i'm building ", "i want to build ",
                                     "i'm trying to "]):
            remember("goals", snippet[:50], snippet, source="conversation")


# ── Memory Commands ──────────────────────────────────────────

    def handle_memory_command(self, command: str) -> str:
        """Handle explicit memory commands from user."""
        lower = command.lower()

        if "remember that" in lower:
            fact = command.split("remember that")[-1].strip()
            remember("user_note", fact[:50], fact)
            return f"Remembered: {fact}"

        if "forget" in lower:
            return "Tell me what specifically to forget and I'll remove it."

        if "what do you know about me" in lower:
            from memory.memory import recall
            memories = recall()
            if not memories:
                return "Nothing stored yet. Tell me about yourself and I'll remember."
            lines = [f"- {m['category']} / {m['key']}: {m['value']}" for m in memories]
            return "Here's what I know:\n" + "\n".join(lines)

        return None


def chat(brain: JarvisBrain = None):
    """Simple terminal chat interface for testing."""
    if brain is None:
        brain = JarvisBrain()

    print("\n" + "="*50)
    print("  JARVIS — Terminal Interface")
    print("  Type 'quit' to exit")
    print("="*50 + "\n")

    while True:
        try:
            user_input = input("You: ").strip()

            if not user_input:
                continue

            if user_input.lower() in ["quit", "exit", "bye"]:
                print("Jarvis: Systems standing by.")
                break

            memory_response = brain.handle_memory_command(user_input)
            if memory_response:
                print(f"\nJarvis: {memory_response}\n")
                continue

            response = brain.think(user_input)
            print(f"\nJarvis: {response}\n")

        except KeyboardInterrupt:
            print("\nJarvis: Systems standing by.")
            break


if __name__ == "__main__":
    from memory.memory import initialize_database
    initialize_database()
    brain = JarvisBrain()
    chat(brain)
