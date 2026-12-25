# Workspace Voice

This module provides desktop audio and streaming protocol for Workspace Voice. It handles:

- Audio input/output through sounddevice
- WebSocket communication with OpenAI's voice API
- Text-to-speech synthesis using ElevenLabs
- Natural conversation flow with interruption handling
- Proper buffering and streaming of audio data

## Key Improvements

1. **Enhanced Audio Streaming**: 
   - Better buffer management to prevent audio cutoffs
   - Improved chunking logic for natural speech flow
   - Optimized TTS parameters to reduce interruptions

2. **Interruption Handling**:
   - Proper handling of user interruptions during replies
   - Better state management during conversation turns
   - Improved voice quality and naturalness

3. **Memory Management**:
   - Prevents memory buildup from large text chunks
   - Optimized audio buffer sizing to prevent overflow
   - Efficient text processing for TTS synthesis

## Configuration

The module reads configuration from environment variables first, then falls back to encrypted settings:

### Environment Variables (Recommended)
Set these environment variables in your system:
```batch
set OPENAI_API_KEY=your_openai_api_key_here
set ELEVEN_LABS_API_KEY=your_elevenlabs_api_key_here
```

The voice ID is not read from the environment. Set it in the app under Settings, then click Save settings. The default is `nCS9KsZnxxk2JLwnb4tJ`.

### Alternative: Encrypted Settings File
If environment variables are not set, the system will fall back to encrypted settings stored in:
`%LOCALAPPDATA%\WorkspaceVoice\settings.dat`

## Usage

### Quick Launch

1. **Windows**:
   - Double-click `launch.bat` to start the voice system
   - Or run: `python launcher.py`

2. **Command Line**:
   ```bash
   cd Code/workspace-voice
   python launcher.py
   ```

### Setup Requirements

1. Install dependencies:
   ```bash
   pip install sounddevice websockets
   ```

2. Set your API keys as environment variables (recommended):
   ```batch
   set OPENAI_API_KEY=your_openai_key_here
   set ELEVEN_LABS_API_KEY=your_elevenlabs_key_here
   ```

3. For permanent setup, add to Windows Environment Variables or your shell profile.

## Troubleshooting

If you see "Please configure your API keys" error:

1. **Check that environment variables are set**:
   ```batch
   echo %OPENAI_API_KEY%
   echo %ELEVEN_LABS_API_KEY%
   ```

2. **Set missing environment variables**:
   ```batch
   set ELEVEN_LABS_API_KEY=your_elevenlabs_key_here
   ```

3. **For permanent setup**, add to your system's environment variables or shell profile.

## Files Included

- `voice.py`: Main voice processing module with all improvements
- `app.py`: GUI application that handles settings and user interface
- `launcher.py`: Simple launcher script
- `launch.bat`: Windows batch file for easy launching
- `README.md`: This documentation file