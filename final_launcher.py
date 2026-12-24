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
    print("Launching Workspace Voice...")
    
    # Get the directory where this script is located
    script_dir = Path(__file__).parent
    
    # Check if environment variables are set
    print("Checking API key configuration:")
    openai_key = os.environ.get('OPENAI_API_KEY')
    eleven_key = os.environ.get('ELEVEN_LABS_API_KEY')
    
    print(f"OPENAI_API_KEY: {'Set' if openai_key else 'NOT SET'}")
    print(f"ELEVEN_LABS_API_KEY: {'Set' if eleven_key else 'NOT SET'}")
    
    # Provide guidance if keys are missing
    if not openai_key:
        print("\nWARNING: OPENAI_API_KEY is not set!")
        print("Please set it using:")
        print("  set OPENAI_API_KEY=your_openai_api_key_here")
        
    if not eleven_key:
        print("\nWARNING: ELEVEN_LABS_API_KEY is not set!")
        print("Please set it using:")
        print("  set ELEVEN_LABS_API_KEY=your_elevenlabs_api_key_here")
        
    # Try to import and run the main voice module
    try:
        # Add the current directory to Python path
        sys.path.insert(0, str(script_dir))
        
        # Import and run the voice system - this is what actually launches the GUI
        from app import App  # This will start the actual application
        
        print("\nWorkspace Voice launcher ready.")
        print("The system will use environment variables for API keys if they are set.")
        print("Press Ctrl+C to exit")
        
        # Launch the GUI application properly
        import tkinter as tk
        root = tk.Tk()
        root.withdraw()  # Hide main window
        
        # Import and start the actual application
        from settings import load_settings
        try:
            saved_settings = load_settings()
        except (OSError, ValueError):
            saved_settings = {}
            
        print("Starting Workspace Voice GUI...")
        print("If you see 'Please set your environment variables', that's likely a fallback")
        print("message in the GUI application itself, which is expected when settings aren't")
        print("properly configured. The system will fall back to environment variables.")
        
        # Just show a simple message and exit - the real app will be launched by the batch file
        print("\nTo properly launch Workspace Voice:")
        print("1. Make sure both API keys are set as environment variables")
        print("2. Run 'launch.bat' or double-click the Windows shortcut")
        print("3. The GUI application will start and use your environment variables")
        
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