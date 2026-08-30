"""
JARVIS MAIN LAUNCHER
The entry point. Run this to start Jarvis.

Usage:
    python main.py           # Text mode
    python main.py --voice   # Voice mode
    python main.py --setup   # First time setup
"""

import sys
import os
import argparse
from pathlib import Path
from dotenv import load_dotenv

# Load environment
env_path = Path(__file__).parent / ".env"
load_dotenv(env_path)

# Add project to path
sys.path.append(str(Path(__file__).parent))

from memory.memory import initialize_database
from core.jarvis import JarvisBrain
from core.personality import get_jarvis_system_prompt
from agents.mac_agent import MacAgent, route_mac_command


def setup():
    """First time setup wizard."""
    print("\n" + "="*50)
    print("  JARVIS — First Time Setup")
    print("="*50)

    env_lines = []

    name = input("\nWhat's your name? ").strip()
    env_lines.append(f"USER_NAME={name}")

    print("\nYou'll need API keys for the following:")
    print("1. OpenAI (primary Jarvis brain + Whisper) — platform.openai.com")
    print("2. Anthropic (automatic Claude fallback) — platform.anthropic.com")
    print("3. ElevenLabs (Voice) — elevenlabs.io\n")

    openai_key = input("OpenAI API key: ").strip()
    env_lines.append(f"OPENAI_API_KEY={openai_key}")

    anthropic_key = input("Anthropic API key (fallback): ").strip()
    env_lines.append(f"ANTHROPIC_API_KEY={anthropic_key}")
    env_lines.append("JARVIS_LLM_PROVIDER=openai")

    elevenlabs_key = input("ElevenLabs API key (press Enter to skip): ").strip()
    if elevenlabs_key:
        env_lines.append(f"ELEVENLABS_API_KEY={elevenlabs_key}")
        voice_id = input("ElevenLabs Voice ID (press Enter to skip): ").strip()
        if voice_id:
            env_lines.append(f"ELEVENLABS_VOICE_ID={voice_id}")

    # Generate secret key
    import secrets
    env_lines.append(f"JARVIS_SECRET_KEY={secrets.token_hex(32)}")

    # Write .env file
    env_path = Path(__file__).parent / ".env"
    with open(env_path, "w") as f:
        f.write("\n".join(env_lines))

    print(f"\n✅ Setup complete. Config saved to .env")
    print(f"Run 'python main.py' to start Jarvis.\n")


def run_text_mode():
    """Run Jarvis in text chat mode."""
    brain = JarvisBrain()
    mac = MacAgent()

    user_name = os.getenv("USER_NAME", "")
    greeting = f"Good to have you back{', ' + user_name if user_name else ''}. Systems online. What do you need?"

    print("\n" + "="*50)
    print("  JARVIS")
    print("  Type 'quit' to exit | 'help' for commands")
    print("="*50)
    print(f"\nJarvis: {greeting}\n")

    while True:
        try:
            user_input = input("You: ").strip()

            if not user_input:
                continue

            if user_input.lower() in ["quit", "exit", "bye", "goodbye"]:
                print("Jarvis: Systems standing by.")
                break

            if user_input.lower() == "help":
                print("""
Jarvis: Here's what I can do right now:

  COMPUTER CONTROL
  - "Open [app]" — launch any Mac app
  - "Close [app]" — quit an app
  - "Open Roblox" — launch Roblox
  - "Volume up/down/mute"
  - "Next/previous song"
  - "Lock screen" / "Sleep Mac"
  - "Take a screenshot"
  - "System info"

  MEMORY
  - "Remember that [fact]"
  - "What do you know about me?"

  GENERAL
  - Ask me anything — research, advice, planning
  - I'll remember our conversations
                """)
                continue

            # Try Mac commands first (fast, no API needed)
            mac_response = route_mac_command(user_input, mac)
            if mac_response:
                # Handle confirmation required
                if mac_response.startswith("CONFIRM_REQUIRED:"):
                    confirm_msg = mac_response.replace("CONFIRM_REQUIRED:", "").strip()
                    print(f"\nJarvis: {confirm_msg} (yes/no)")
                    confirm = input("You: ").strip().lower()
                    if confirm in ["yes", "y", "yeah", "yep", "do it"]:
                        # Re-run with confirm=False
                        mac_response = route_mac_command(user_input + " confirmed", mac)
                        print(f"\nJarvis: {mac_response or 'Done.'}\n")
                    else:
                        print("\nJarvis: Cancelled.\n")
                else:
                    print(f"\nJarvis: {mac_response}\n")
                continue

            # Memory commands
            memory_response = brain.handle_memory_command(user_input)
            if memory_response:
                print(f"\nJarvis: {memory_response}\n")
                continue

            # Full provider-routed brain response (GPT primary, Claude fallback)
            response = brain.think(user_input)
            print(f"\nJarvis: {response}\n")

        except KeyboardInterrupt:
            print("\nJarvis: Systems standing by.")
            break
        except Exception as e:
            print(f"\nJarvis: Something went wrong — {str(e)}\n")


def run_voice_mode():
    """Run Jarvis in voice mode."""
    from voice.listener import JarvisListener
    from voice.speaker import JarvisSpeaker

    brain = JarvisBrain()
    mac = MacAgent()
    listener = JarvisListener()
    speaker = JarvisSpeaker()

    user_name = os.getenv("USER_NAME", "")
    greeting = f"Good to have you back{', ' + user_name if user_name else ''}. Systems online."

    print("\n" + "="*50)
    print("  JARVIS — Voice Mode")
    print(f"  Wake word: 'Jarvis' | Ctrl+C to exit")
    print("="*50 + "\n")

    speaker.speak(greeting)

    def handle_command(text: str):
        print(f"\nYou: {text}")

        # Try Mac commands first
        mac_response = route_mac_command(text, mac)
        if mac_response and not mac_response.startswith("CONFIRM_REQUIRED"):
            print(f"Jarvis: {mac_response}")
            speaker.speak(mac_response)
            return

        # Full AI response
        response = brain.think(text)
        print(f"Jarvis: {response}")
        speaker.speak(response)

    # Start wake word detection
    listener.listen_for_wake_word(handle_command)

    print("👂 Listening for 'Jarvis'... (Ctrl+C to quit)\n")

    try:
        import time
        while True:
            time.sleep(0.1)
    except KeyboardInterrupt:
        print("\nJarvis: Systems standing by.")
        listener.cleanup()


def show_log(session_id: str | None):
    from core.conversation_logger import (
        get_session_log, get_session_stats, format_stats_block,
        get_latest_session_id,
    )
    sid = session_id or get_latest_session_id()
    if not sid:
        print("No conversation logs found yet.")
        return
    print(get_session_log(sid))
    stats = get_session_stats(sid)
    print(format_stats_block(stats))


def main():
    parser = argparse.ArgumentParser(description="Jarvis AI Assistant")
    parser.add_argument("--voice", action="store_true", help="Run in voice mode")
    parser.add_argument("--setup", action="store_true", help="Run first-time setup")
    parser.add_argument(
        "--log", nargs="?", const="__latest__", metavar="SESSION_ID",
        help="Print transcript for a session (omit ID for most recent)",
    )
    args = parser.parse_args()

    # Initialize database
    initialize_database()

    if args.setup:
        setup()
    elif args.log is not None:
        show_log(None if args.log == "__latest__" else args.log)
    elif args.voice:
        run_voice_mode()
    else:
        run_text_mode()


if __name__ == "__main__":
    main()
