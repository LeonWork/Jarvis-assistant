"""
GOOGLE RE-AUTHENTICATION SCRIPT
Run this interactively whenever the Google OAuth token expires or is revoked
(the "invalid_grant: Token has been expired or revoked." error):

    python tools/auth_google.py

Opens a browser window for the OAuth consent flow and saves a fresh token to
config/google_token.json. Scopes and paths are imported from tools.gmail_calendar
so there is a single source of truth.
"""

import sys
from pathlib import Path

sys.path.append(str(Path(__file__).parent.parent))

from tools.gmail_calendar import SCOPES, CREDENTIALS_PATH, TOKEN_PATH

try:
    from google_auth_oauthlib.flow import InstalledAppFlow
except ImportError:
    print("⚠️  Google libraries not installed.")
    print("Run: pip3 install google-auth google-auth-oauthlib google-auth-httplib2 google-api-python-client")
    sys.exit(1)


def main():
    if not CREDENTIALS_PATH.exists():
        print(f"❌ Client credentials not found at {CREDENTIALS_PATH}")
        print("Download an OAuth client ID (Desktop app) from Google Cloud Console "
              "and save it there first.")
        sys.exit(1)

    print("🔐 Starting Google OAuth flow — a browser window will open...")
    flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
    creds = flow.run_local_server(port=0)

    TOKEN_PATH.write_text(creds.to_json())
    print(f"✅ Token saved to {TOKEN_PATH} — expires {creds.expiry}")
    print("Gmail + Calendar will reconnect automatically on the next call "
          "(no Jarvis restart needed).")


if __name__ == "__main__":
    main()
