#!/usr/bin/env python3
"""
Workspace Voice Launcher
Simple launcher for the Workspace Voice system.
"""

import os
import sys
from pathlib import Path

def main():
    """Launch the Workspace Voice system."""
    # Get the directory where this script is located
    script_dir = Path(__file__).parent
    
    # Add the current directory to Python path
    sys.path.insert(0, str(script_dir))
    
    try:
        # Import and run the main application from app.py
        from app import main as app_main
        app_main()
        
    except ImportError as e:
        print(f"Error importing voice module: {e}")
        print("Make sure you have all dependencies installed:")
        print("  pip install sounddevice websockets")
        return 1
    except Exception as e:
        print(f"Error launching Workspace Voice: {e}")
        import traceback
        traceback.print_exc()
        return 1
    
    return 0

if __name__ == "__main__":
    sys.exit(main())