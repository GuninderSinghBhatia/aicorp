// Browser voice for meetings. FROZEN exports (Phase 0); stream S3 implements.
// Speech to text for the owner (push to talk) and text to speech for agents' meeting lines,
// both with the Web Speech API. No audio leaves the browser; recognised text goes to the
// API as POST /api/runs/{id}/say {"text", "source": "voice"} (the caller does that).
// Every function must degrade gracefully when the browser lacks an API (return false /
// no-op), so the office UI works without voice.

/** {stt: bool, tts: bool} — what this browser supports. */
export function voiceSupport() {
  throw new Error("not implemented");
}

/**
 * Create the voice controller.
 * config: VoiceConfig JSON from GET /api/voice/config.
 * handlers: {onTranscript(text, isFinal), onListening(bool), onError(message)}.
 * Returns {
 *   startListening(): bool,      // push-to-talk pressed
 *   stopListening(): void,       // released; the final transcript arrives via onTranscript
 *   speak(speaker, text): void,  // queue an agent's line (each speaker keeps one voice)
 *   cancelSpeech(): void,        // stop and clear the queue
 *   setMuted(bool): void,
 *   bindPushToTalk(element, keyTarget): () => void  // wires mouse/touch + key; returns unbind
 * }
 */
export function createVoice(config, handlers) {
  throw new Error("not implemented");
}

/** Stable per-speaker voice settings {pitch, rate} from config.voices or a name hash. */
export function voiceFor(config, speaker) {
  throw new Error("not implemented");
}
