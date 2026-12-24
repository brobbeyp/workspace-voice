#!/usr/bin/env python3
"""Test script to verify environment variables are being read correctly."""

import os

def test_environment_variables():
    print("Testing environment variable configuration:")
    
    # Test each environment variable
    openai_key = os.environ.get('OPENAI_API_KEY')
    eleven_key = os.environ.get('ELEVEN_LABS_API_KEY') 
    voice_id = os.environ.get('VOICE_ID')
    
    print(f"OPENAI_API_KEY: {'Set' if openai_key else 'Not set'}")
    print(f"ELEVEN_LABS_API_KEY: {'Set' if eleven_key else 'Not set'}")
    print(f"VOICE_ID: {'Set' if voice_id else 'Not set'}")
    
    if openai_key:
        print(f"OPENAI_API_KEY length: {len(openai_key)}")
    if eleven_key:
        print(f"ELEVEN_LABS_API_KEY length: {len(eleven_key)}")
    if voice_id:
        print(f"VOICE_ID value: {voice_id}")
    
    # Test fallback behavior
    fallback_openai = os.environ.get('OPENAI_API_KEY', 'DEFAULT_OPENAI_KEY')
    fallback_eleven = os.environ.get('ELEVEN_LABS_API_KEY', 'DEFAULT_ELEVEN_KEY')
    
    print("\nFallback test:")
    print(f"OPENAI_API_KEY (with fallback): {fallback_openai}")
    print(f"ELEVEN_LABS_API_KEY (with fallback): {fallback_eleven}")

if __name__ == "__main__":
    test_environment_variables()