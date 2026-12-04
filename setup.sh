#!/bin/bash

# SurGen Setup Script
# Initializes the multi-agent system

set -e

echo "=========================================="
echo "SurGen Setup"
echo "=========================================="
echo ""

# Check Python version
echo "[1/5] Checking Python version..."
python_version=$(python3 --version 2>&1 | awk '{print $2}')
echo "    Found Python $python_version"

# Check if pip is available
echo ""
echo "[2/5] Checking pip..."
if ! command -v pip3 &> /dev/null; then
    echo "    ERROR: pip3 not found. Please install pip."
    exit 1
fi
echo "    ✓ pip3 available"

# Create virtual environment
echo ""
echo "[3/5] Creating Python virtual environment (.venv)..."
if [ -d ".venv" ]; then
    echo "    ℹ Virtual environment already exists"
else
    # --system-site-packages reuses any already-installed heavy packages
    # (e.g. torch) instead of downloading them again.
    python3 -m venv --system-site-packages .venv
    echo "    ✓ Virtual environment created"
fi

# Activate virtual environment and install dependencies
echo ""
echo "[4/5] Installing Python dependencies in virtual environment..."
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
echo "    ✓ Dependencies installed in .venv"

# Check LLM API configuration
echo ""
echo "[5/6] Checking LLM API configuration..."
if [ ! -f .env ]; then
    echo "    WARNING: .env not found"
    echo "    Copy .env.example to .env and set LLM_API_STYLE / LLM_API_BASE / LLM_API_KEY / LLM_MODEL"
elif grep -qE '^LLM_MODEL=.+' .env && grep -qE '^LLM_API_BASE=.+' .env; then
    echo "    ✓ LLM API settings found in .env"
else
    echo "    WARNING: LLM API settings are incomplete in .env"
    echo "    Set LLM_API_STYLE, LLM_API_BASE, LLM_API_KEY, and LLM_MODEL"
fi

# Make scripts executable
echo ""
echo "[6/6] Making scripts executable..."
chmod +x surgen.py
echo "    ✓ surgen.py is executable"


# Final instructions
echo ""
echo "=========================================="
echo "Setup Complete!"
echo "=========================================="
echo ""
echo "⚠️  IMPORTANT: Activate the virtual environment before running:"
echo "   source .venv/bin/activate"
echo ""
echo "Next steps:"
echo ""
echo "1. Define your research scope (IMPORTANT):"
echo "   python -m src.theme_builder template"
echo "   nano theme_input.json"
echo "   python -m src.theme_builder build"
echo ""
echo "2. Add your PDF papers to the papers/ directory:"
echo "   cp /path/to/papers/*.pdf papers/"
echo ""
echo "3. Run the complete pipeline:"
echo "   python3 surgen.py"
echo ""
echo "4. Find your survey in:"
echo "   SURVEY.md"
echo ""
echo "Optional: Verify the database schema:"
echo "   python -m scripts.init_database"
echo ""
echo "To deactivate the virtual environment later:"
echo "   deactivate"
echo ""
echo "For more information, see docs/README.md"
echo ""
