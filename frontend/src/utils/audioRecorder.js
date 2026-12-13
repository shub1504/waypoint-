// Browser WAV recorder (16kHz mono 16-bit PCM) with optional silence detection and 30s cap.

const TARGET_SAMPLE_RATE = 16000;
const DEFAULT_SILENCE_MS = 2000;
const DEFAULT_MAX_MS = 29000;
const SPEECH_RMS_THRESHOLD = 0.015;

function downsampleBuffer(buffer, inputRate, outputRate) {
  if (inputRate === outputRate) return buffer;
  const ratio = inputRate / outputRate;
  const newLength = Math.round(buffer.length / ratio);
  const result = new Float32Array(newLength);
  let offsetResult = 0;
  let offsetBuffer = 0;
  while (offsetResult < result.length) {
    const nextOffsetBuffer = Math.round((offsetResult + 1) * ratio);
    let accum = 0;
    let count = 0;
    for (let i = offsetBuffer; i < nextOffsetBuffer && i < buffer.length; i++) {
      accum += buffer[i];
      count++;
    }
    result[offsetResult] = count > 0 ? accum / count : 0;
    offsetResult++;
    offsetBuffer = nextOffsetBuffer;
  }
  return result;
}

function encodeWav(samples, sampleRate) {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);

  const writeString = (offset, str) => {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeString(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  writeString(8, "WAVE");
  writeString(12, "fmt ");
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true); // byte rate
  view.setUint16(32, 2, true); // block align
  view.setUint16(34, 16, true); // bits per sample
  writeString(36, "data");
  view.setUint32(40, samples.length * 2, true);

  let offset = 44;
  for (let i = 0; i < samples.length; i++, offset += 2) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Blob([buffer], { type: "audio/wav" });
}

export async function createWavRecorder({
  autoStopOnSilence = false,
  silenceMs = DEFAULT_SILENCE_MS,
  maxMs = DEFAULT_MAX_MS,
  onSilence,
  onMaxDuration,
} = {}) {
  if (!navigator.mediaDevices?.getUserMedia) {
    throw new Error("Microphone recording is not supported in this browser. You can type your message instead.");
  }

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    if (err?.name === "NotAllowedError" || err?.name === "PermissionDeniedError") {
      throw new Error("Microphone permission was denied. Please allow mic access or type your message.");
    }
    throw new Error("Could not access microphone: " + (err?.message || "unknown error"));
  }

  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  const ctx = new AudioCtx();
  const source = ctx.createMediaStreamSource(stream);
  const processor = ctx.createScriptProcessor(4096, 1, 1);
  const chunks = [];
  let stopped = false;
  let heardSpeech = false;
  let lastSpeechAt = Date.now();
  let silenceTriggered = false;

  const maxTimer = setTimeout(() => {
    if (!stopped) onMaxDuration?.();
  }, maxMs);

  processor.onaudioprocess = (e) => {
    if (stopped) return;
    const input = e.inputBuffer.getChannelData(0);
    chunks.push(new Float32Array(input));

    if (autoStopOnSilence && !silenceTriggered) {
      let sum = 0;
      for (let i = 0; i < input.length; i++) sum += input[i] * input[i];
      const rms = Math.sqrt(sum / input.length);
      const now = Date.now();
      if (rms >= SPEECH_RMS_THRESHOLD) {
        heardSpeech = true;
        lastSpeechAt = now;
      } else if (heardSpeech && now - lastSpeechAt >= silenceMs) {
        silenceTriggered = true;
        onSilence?.();
      }
    }
  };

  source.connect(processor);
  processor.connect(ctx.destination);

  const cleanup = () => {
    stopped = true;
    clearTimeout(maxTimer);
    try { processor.disconnect(); } catch {}
    try { source.disconnect(); } catch {}
    stream.getTracks().forEach((t) => t.stop());
    if (ctx.state !== "closed") {
      ctx.close().catch(() => {});
    }
  };

  return {
    stop() {
      if (stopped) return null;
      const inputRate = ctx.sampleRate;
      cleanup();
      const totalLen = chunks.reduce((acc, c) => acc + c.length, 0);
      const merged = new Float32Array(totalLen);
      let pos = 0;
      for (const c of chunks) {
        merged.set(c, pos);
        pos += c.length;
      }
      const downsampled = downsampleBuffer(merged, inputRate, TARGET_SAMPLE_RATE);
      return encodeWav(downsampled, TARGET_SAMPLE_RATE);
    },
    cancel() {
      if (!stopped) cleanup();
    },
  };
}
