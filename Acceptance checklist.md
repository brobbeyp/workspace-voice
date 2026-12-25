---
tags:
  - reference
  - workspace
---

# Workspace Voice acceptance checklist

The prototype demonstrated a conversation using the selected ElevenLabs voice. The recovery code has passed simulated tests. Physical USB reconnect in a live call remains unverified. The Qt headset tester is an existing starting point for checking device behavior on Windows. Its simulated selection test verifies that it recognizes a missing device when the same identifier returns.

## Before choosing an implementation

- [ ] Try at least one maintained voice client or SDK example on Windows using the hardware this app is meant for. Start with a working call and run the hardware checks below before investing in customization.
- [ ] Confirm how the candidate supports custom ElevenLabs playback. Identify which audio and call behaviors it supplies and which the app would have to own. Record any missing capability before choosing an approach.

## Live acceptance checks

- [ ] Start and stop a call, then start a fresh one. Verify microphone capture, playback, and that stopping releases the devices and ends the connection.
- [ ] Unplug the selected mic mid-call. The app shows that capture stopped, stays responsive, and keeps the conversation open if the connection is healthy. It asks before using a different microphone.
- [ ] Replug the same mic and speak. Verify that new audio reaches the call and that the app can respond. Then deliberately choose a different mic and verify it captures from that device.
- [ ] Interrupt a reply. The old audio stops and stays stopped when the next reply starts. Test a longer reply and a brief network interruption. Verify the app makes it clear whether it recovered the call, started a fresh one, or needs manual action.
- [ ] Confirm the selected ElevenLabs voice is audible and survives reopening. Pick a different voice during a call and check that the next reply uses it. Check that the Call tab names the microphone and speakers the call is really using, including after Reconnect microphone. Tell the assistant a lasting fact and ask it to remember another. Check that the notice appears, both are used in the next call, and "forget that" removes one. Verify a failed request gives a clear next action and the user can end or restart the call.

Record the Windows audio device, what was actually tried, what happened, and any remaining gaps. Use **prototype** while essential behaviors are unverified. Use **ready for regular use** when the intended setup passes the live checks. Simulated tests are useful regression checks alongside the hardware results.
