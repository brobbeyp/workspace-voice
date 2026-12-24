#!/usr/bin/env python3
"""Test script to verify API key loading works properly."""

import os
from pathlib import Path

def test_key_loading():
    print("=== Testing API Key Loading ===")
    
    # Test environment variables
    openai_key = os.environ.get('OPENAI_API_KEY')
    eleven_key = os.environ.get('ELEVEN_LABS_API_KEY')
    
    print(f"OPENAI_API_KEY: {openai_key[:20] if openai_key else 'NOT SET'}...")
    print(f"ELEVEN_LABS_API_KEY: {eleven_key[:20] if eleven_key else 'NOT SET'}...")
    
    # Test the fallback logic from app.py
    saved_openai = "saved_openai_key"  # This would come from settings file
    saved_eleven = "saved_eleven_key"  # This would come from settings file
    
    final_openai = os.getenv("OPENAI_API_KEY", saved_openai)
    final_eleven = os.getenv("ELEVEN_LABS_API_KEY", saved_eleven)
    
    print(f"\nWith fallback logic:")
    print(f"Final OPENAI_API_KEY: {final_openai}")
    print(f"Final ELEVEN_LABS_API_KEY: {final_eleven}")
    
    # Test what happens when both are set
    if openai_key and eleven_key:
        print("\n[SUCCESS] All environment variables are properly set!")
        return True
    elif openai_key:
        print("\n[WARNING] Only OPENAI_API_KEY is set")
        return True
    elif eleven_key:
        print("\n[WARNING] Only ELEVEN_LABS_API_KEY is set")
        return True
    else:
        print("\n[ERROR] No API keys found in environment variables")
        return False

if __name__ == "__main__":
    test_key_loading()