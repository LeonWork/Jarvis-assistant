#!/bin/bash
# ============================================================
# JARVIS SETUP SCRIPT FOR MAC
# Run this once to set everything up
# Usage: chmod +x setup.sh && ./setup.sh
# ============================================================

echo ""
echo "=================================="
echo "  JARVIS — Mac Setup"
echo "=================================="
echo ""

# Check Python version
python_version=$(python3 --version 2>&1 | awk '{print $2}')
echo "✅ Python: $python_version"

# Check Homebrew
if ! command -v brew &> /dev/null; then
    echo "Installing Homebrew..."
    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
else
    echo "✅ Homebrew already installed"
fi

# Install portaudio (needed for PyAudio / voice input)
echo "Installing audio dependencies..."
brew install portaudio

# Create virtual environment
echo "Creating Python virtual environment..."
python3 -m venv venv
source venv/bin/activate

# Install Python dependencies
echo "Installing Python packages..."
pip install --upgrade pip
pip install -r requirements.txt

# Install Playwright browsers (for web automation later)
echo "Installing Playwright..."
playwright install chromium

# Copy .env template if .env doesn't exist
if [ ! -f .env ]; then
    cp .env.example .env
    echo ""
    echo "⚠️  .env file created — add your API keys before running Jarvis"
fi

# Create memory directory
mkdir -p memory logs

echo ""
echo "=================================="
echo "  Setup Complete!"
echo "=================================="
echo ""
echo "Next steps:"
echo "  1. Add your API keys to .env"
echo "  2. Run: source venv/bin/activate"
echo "  3. Run: python main.py --setup"
echo "  4. Run: python main.py"
echo ""
echo "Voice mode:"
echo "  python main.py --voice"
echo ""
