import { useEffect, useMemo, useRef, useState } from "react";
import { KIND_ICON, STATUS, ago, authHeaders, get, inr, post } from "../api.js";
import { useUI } from "../ui.js";
import { createWavRecorder } from "../utils/audioRecorder.js";
import { Icon } from "./Icons.jsx";
import RebookOffer from "./RebookOffer.jsx";

const VOICE_LANGUAGES = [
  { code: "hi-IN,en-IN", label: "Hindi + English" },
  { code: "indic-auto", label: "Auto-detect (All 10)" },
  { code: "hi-IN", label: "Hindi (हिन्दी)" },
  { code: "en-IN", label: "English (India)" },
  { code: "bn-IN", label: "Bengali (বাংলা)" },
  { code: "gu-IN", label: "Gujarati (ગુજરાતી)" },
  { code: "kn-IN", label: "Kannada (ಕನ್ನಡ)" },
  { code: "ml-IN", label: "Malayalam (മലയാളം)" },
  { code: "mr-IN", label: "Marathi (मराठी)" },
  { code: "pa-IN", label: "Punjabi (ਪੰਜਾਬੀ)" },
  { code: "ta-IN", label: "Tamil (தமிழ்)" },
  { code: "te-IN", label: "Telugu (తెలుగు)" },
];

function ttsLangFor(sttCode, detectedCode) {
  if (detectedCode && detectedCode !== "indic-auto" && !detectedCode.includes(",")) {
    return detectedCode;
  }
  if (!sttCode || sttCode === "indic-auto" || sttCode.includes(",")) {
    return "auto";
  }
  return sttCode;
}

function splitCompleteSentences(text, flushAll = false) {
  const sentences = [];
  let start = 0;
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (ch === "." || ch === "?" || ch === "!" || ch === "।") {
      const prev = i > 0 ? text[i - 1] : "";
      const next = i + 1 < text.length ? text[i + 1] : "";
      // Never split inside numbers like 1.5 or 2.4h
      if (ch === "." && /\d/.test(prev) && /\d/.test(next)) continue;
      const atEnd = i + 1 === text.length;
      if ((atEnd && flushAll) || /\s/.test(next)) {
        const piece = text.slice(start, i + 1).trim();
        if (piece) sentences.push(piece);
        start = i + 1;
      }
    }
  }
  if (flushAll && start < text.length) {
    const tail = text.slice(start).trim();
    if (tail) sentences.push(tail);
    start = text.length;
  }
  return { sentences, consumed: start };
}

const START = ["How much budget is left?", "What is my auto-rebook limit?", "Why did you pick that?", "Show my bookings"];
const START_ADK = ["How much budget is left?", "Show cheaper options for my hotel", "Cancel my trip, my plans changed", "Why did you pick that?"];

function getThreadId(memberId) {
  const key = "waypoint_langgraph_thread_" + memberId;
  let id = localStorage.getItem(key);
  if (!id) {
    id = globalThis.crypto?.randomUUID?.() || ("wp-" + Date.now() + "-" + Math.random().toString(36).slice(2));
    localStorage.setItem(key, id);
  }
  return id;
}

async function streamAgent(path, body, handlers) {
  const response = await fetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json", "Accept": "text/event-stream", ...authHeaders() },
    body: JSON.stringify(body)
  });
  if (!response.ok) {
    const err = await response.json().catch(() => ({}));
    throw new Error(err.detail || `Request failed (${response.status})`);
  }
  if (!response.body) throw new Error("Streaming response is unavailable.");

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  let tokenText = "";

  const dispatch = (block) => {
    let event = "message";
    const data = [];
    block.split(/\r?\n/).forEach((line) => {
      if (line.startsWith("event:")) event = line.slice(6).trim();
      if (line.startsWith("data:")) data.push(line.slice(5).trim());
    });
    if (!data.length) return;
    let payload;
    try { payload = JSON.parse(data.join("\n")); } catch { return; }

    if (event === "display") {
      handlers.onDisplay?.(payload);
    } else if (event === "token") {
      tokenText += payload.content || "";
      handlers.onToken?.(tokenText);
    } else if (event === "progress") {
      handlers.onProgress?.(payload.name || payload.event || "Working...");
    } else if (event === "interrupt") {
      handlers.onInterrupt?.(payload.payload || payload);
    } else if (event === "complete") {
      handlers.onComplete?.(payload.state || payload, tokenText);
    } else if (event === "error") {
      throw new Error(payload.message || "Travel agent error");
    }
  };

  while (true) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const blocks = buffer.split(/\r?\n\r?\n/);
    buffer = blocks.pop() || "";
    blocks.forEach(dispatch);
  }
  buffer += decoder.decode();
  if (buffer.trim()) dispatch(buffer);
}

export default function Chat() {
  const ui = useUI();
  const me = ui.members.find((m) => m.id === ui.memberId);
  const memberId = String(ui.memberId);
  const STORAGE_KEY = "waypoint_chat_history";

  const [typed, setTyped] = useState(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      return saved ? JSON.parse(saved) : {};
    } catch {
      return {};
    }
  });

  useEffect(() => {
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(typed));
    } catch {}
  }, [typed]);

  const [suggest, setSuggest] = useState(START);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [engine, setEngine] = useState("rules");
  const [interrupt, setInterrupt] = useState(null);
  const [selectedIds, setSelectedIds] = useState([]);
  const [progress, setProgress] = useState("");
  const [voiceLang, setVoiceLang] = useState("hi-IN,en-IN");
  const [detectedLang, setDetectedLang] = useState("");
  const [isRecording, setIsRecording] = useState(false);
  const [isTranscribing, setIsTranscribing] = useState(false);
  const [speakingIdx, setSpeakingIdx] = useState(null);
  const [voiceError, setVoiceError] = useState("");
  const [voiceMode, setVoiceMode] = useState(false);
  const [voiceState, setVoiceState] = useState("idle"); // idle | listening | thinking | speaking
  const [lastHeard, setLastHeard] = useState("");
  const [lastReply, setLastReply] = useState("");
  const [lastDetails, setLastDetails] = useState(null);
  const [lastActions, setLastActions] = useState([]);
  const recorderRef = useRef(null);
  const audioRef = useRef(null);
  const audioUrlRef = useRef(null);
  const ttsAbortRef = useRef(null);
  const ttsCtxRef = useRef(null);
  const ttsSourcesRef = useRef([]);
  const voiceModeRef = useRef(false);
  const end = useRef(null);

  useEffect(() => {
    voiceModeRef.current = voiceMode;
  }, [voiceMode]);
  const threadId = useMemo(() => getThreadId(memberId), [memberId]);

  useEffect(() => {
    get("/api/system/status").then((h) => {
      setEngine(h.chat || "rules");
      if (h.chat === "adk") setSuggest(START_ADK);
    }).catch(() => {});
  }, []);

  useEffect(() => {
    let active = true;
    setInterrupt(null);
    setSelectedIds([]);
    get("/api/travel-agent/state/" + encodeURIComponent(threadId))
      .then((r) => {
        if (!active) return;
        const pending = r.interrupts?.[0];
        if (pending) setInterrupt(pending);
      })
      .catch(() => {});
    return () => { active = false; };
  }, [threadId]);

  const thread = useMemo(() => {
    const own = typed[memberId] || [];
    const decisions = ui.decisions
      .filter((d) => d.member_id === ui.memberId)
      .map((d) => ({ kind: "decision", d, t: new Date(d.created_at).getTime() }));
    const hello = {
      kind: "text", from: "bot", t: 0,
      text: `Hi ${me ? me.name.split(" ")[0] : ""}, I'm Waypoint. I'll message you here whenever something on your trip changes. You can also ask me about your budget, limits or bookings.`
    };
    return [hello, ...own.map((m) => ({ kind: "text", ...m })), ...decisions].sort((a, b) => a.t - b.t);
  }, [typed, ui.decisions, memberId, ui.memberId, me]);

  useEffect(() => {
    end.current?.scrollIntoView({ block: "end", behavior: "smooth" });
  }, [thread.length, busy, interrupt, progress]);

  const stopPlayback = () => {
    if (ttsAbortRef.current) {
      ttsAbortRef.current.abort();
      ttsAbortRef.current = null;
    }
    if (ttsSourcesRef.current.length) {
      ttsSourcesRef.current.forEach((src) => {
        try { src.onended = null; src.stop(); } catch {}
      });
      ttsSourcesRef.current = [];
    }
    if (ttsCtxRef.current) {
      const ctx = ttsCtxRef.current;
      ttsCtxRef.current = null;
      if (ctx.state !== "closed") ctx.close().catch(() => {});
    }
    if (audioRef.current) {
      audioRef.current.pause();
      audioRef.current.src = "";
      audioRef.current = null;
    }
    if (audioUrlRef.current) {
      URL.revokeObjectURL(audioUrlRef.current);
      audioUrlRef.current = null;
    }
    setSpeakingIdx(null);
    setVoiceState((st) => (st === "speaking" ? "idle" : st));
  };

  useEffect(() => {
    return () => {
      recorderRef.current?.cancel();
      stopPlayback();
    };
  }, []);

  const transcribeBlob = async (wavBlob) => {
    if (!wavBlob) return "";
    const fd = new FormData();
    fd.append("audio_file", wavBlob, "recording.wav");
    fd.append("member_id", String(ui.memberId));
    fd.append("language_code", voiceLang);
    const resp = await fetch("/api/transcribe", { method: "POST", headers: { ...authHeaders() }, body: fd });
    if (!resp.ok) {
      const err = await resp.json().catch(() => ({}));
      throw new Error(err.detail || `Transcription failed (${resp.status})`);
    }
    const data = await resp.json();
    if (data.detected_language_code) setDetectedLang(data.detected_language_code);
    return {
      transcript: (data.transcript || "").trim(),
      detectedLanguage: data.detected_language_code || "",
    };
  };

  const playSpeech = async (replyText, idx, langOverride, opts = {}) => {
    const { keepState = false, orderNum = 1 } = opts;
    if (!keepState) stopPlayback();
    setVoiceError("");
    setSpeakingIdx(idx);
    if (idx === "voice-mode") setVoiceState("speaking");

    const lang = langOverride || ttsLangFor(voiceLang, detectedLang);
    const reqBody = JSON.stringify({
      member_id: String(ui.memberId),
      text: replyText,
      language: lang,
    });

    const controller = new AbortController();
    ttsAbortRef.current = controller;

    // Try Gnani Streaming TTS (SSE) and wait until ALL scheduled audio finishes playing
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (AudioCtx) {
      for (let attempt = 0; attempt < 2; attempt++) {
        try {
          const resp = await fetch("/api/speak/stream", {
            method: "POST",
            cache: "no-store",
            headers: { "Content-Type": "application/json", "Accept": "text/event-stream", ...authHeaders() },
            body: reqBody,
            signal: controller.signal,
          });
          if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            if (resp.status === 422 || resp.status === 400 || resp.status === 503) {
              throw Object.assign(new Error(err.detail || `Speech playback failed (${resp.status})`), { fatal: true });
            }
            throw new Error(err.detail || `Streaming TTS failed (${resp.status})`);
          }
          if (!resp.body) throw new Error("Streaming body unavailable");

          const ctx = new AudioCtx();
          ttsCtxRef.current = ctx;
          if (ctx.state === "suspended") await ctx.resume();

          let nextStartTime = ctx.currentTime;
          let streamDone = false;
          let activeCount = 0;
          let receivedAudio = false;
          let totalAudioBytes = 0;
          let wavSampleRate = 24000;
          let wavChannels = 1;
          let headerParsed = false;

          let resolvePlayback;
          const playbackDone = new Promise((res) => { resolvePlayback = res; });

          const finishClip = () => {
            if (ttsSourcesRef.current.length) {
              ttsSourcesRef.current = [];
            }
            if (ttsCtxRef.current === ctx) {
              ttsCtxRef.current = null;
              if (ctx.state !== "closed") ctx.close().catch(() => {});
            }
            if (!keepState) {
              setSpeakingIdx(null);
              setVoiceState((st) => (st === "speaking" ? "idle" : st));
            }
            resolvePlayback();
          };

          const scheduleChunk = (b64Audio) => {
            if (controller.signal.aborted || !ttsCtxRef.current) return;
            const bin = atob(b64Audio);
            const bytes = new Uint8Array(bin.length);
            for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
            totalAudioBytes += bytes.length;

            let pcmOffset = 0;
            if (!headerParsed && bytes.length >= 44 &&
                bytes[0] === 0x52 && bytes[1] === 0x49 && bytes[2] === 0x46 && bytes[3] === 0x46) {
              const view = new DataView(bytes.buffer);
              wavChannels = view.getUint16(22, true) || 1;
              wavSampleRate = view.getUint32(24, true) || 24000;
              pcmOffset = 44;
              headerParsed = true;
            } else {
              headerParsed = true;
            }

            const pcmByteLen = bytes.length - pcmOffset;
            const totalSamples = Math.floor(pcmByteLen / 2);
            const frames = Math.floor(totalSamples / wavChannels);
            if (frames <= 0) return;

            const audioBuffer = ctx.createBuffer(wavChannels, frames, wavSampleRate);
            const int16 = new Int16Array(bytes.buffer, pcmOffset, frames * wavChannels);
            for (let ch = 0; ch < wavChannels; ch++) {
              const channelData = audioBuffer.getChannelData(ch);
              for (let i = 0; i < frames; i++) {
                channelData[i] = int16[i * wavChannels + ch] / 32768.0;
              }
            }

            const src = ctx.createBufferSource();
            src.buffer = audioBuffer;
            src.connect(ctx.destination);
            const startAt = Math.max(ctx.currentTime, nextStartTime);
            nextStartTime = startAt + audioBuffer.duration;
            activeCount += 1;
            receivedAudio = true;
            ttsSourcesRef.current.push(src);
            src.onended = () => {
              activeCount -= 1;
              if (streamDone && activeCount <= 0) {
                finishClip();
              }
            };
            src.start(startAt);
          };

          const reader = resp.body.getReader();
          const decoder = new TextDecoder();
          let buffer = "";

          const handleBlock = (block) => {
            let evt = "message";
            const dataLines = [];
            block.split(/\r?\n/).forEach((line) => {
              if (line.startsWith("event:")) evt = line.slice(6).trim();
              if (line.startsWith("data:")) dataLines.push(line.slice(5).trim());
            });
            if (!dataLines.length) return;
            let payload;
            try { payload = JSON.parse(dataLines.join("\n")); } catch { return; }
            if (evt === "error") {
              throw new Error(payload.message || "Streaming TTS error");
            }
            if (payload.audio) {
              scheduleChunk(payload.audio);
            }
          };

          while (true) {
            const { value, done } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const blocks = buffer.split(/\r?\n\r?\n/);
            buffer = blocks.pop() || "";
            blocks.forEach(handleBlock);
          }
          buffer += decoder.decode();
          if (buffer.trim()) handleBlock(buffer);

          streamDone = true;
          if (!receivedAudio) throw new Error("No audio chunks received");
          console.info(`[TTS] piece #${orderNum} status=${resp.status} bytes=${totalAudioBytes}`);
          if (activeCount <= 0) finishClip();
          await playbackDone;
          return;
        } catch (e) {
          if (controller.signal.aborted) return;
          if (e.fatal) {
            stopPlayback();
            setVoiceError(e.message);
            return;
          }
          if (ttsSourcesRef.current.length) {
            ttsSourcesRef.current.forEach((src) => { try { src.onended = null; src.stop(); } catch {} });
            ttsSourcesRef.current = [];
          }
          if (ttsCtxRef.current) {
            const ctx = ttsCtxRef.current;
            ttsCtxRef.current = null;
            if (ctx.state !== "closed") ctx.close().catch(() => {});
          }
          if (attempt === 0) continue; // retry failed piece once before falling back
        }
      }
    }

    // Fallback to single-file POST /api/speak and wait for playback to finish
    try {
      const resp = await fetch("/api/speak", {
        method: "POST",
        cache: "no-store",
        headers: { "Content-Type": "application/json", ...authHeaders() },
        body: reqBody,
        signal: controller.signal,
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || `Speech playback failed (${resp.status})`);
      }
      const blob = await resp.blob();
      console.info(`[TTS-fallback] piece #${orderNum} status=${resp.status} bytes=${blob.size}`);
      const url = URL.createObjectURL(blob);
      audioUrlRef.current = url;
      const audio = new Audio(url);
      audioRef.current = audio;
      await new Promise((resolve) => {
        audio.onended = () => {
          if (audioUrlRef.current === url) {
            URL.revokeObjectURL(url);
            audioUrlRef.current = null;
          }
          audioRef.current = null;
          if (!keepState) stopPlayback();
          resolve();
        };
        audio.onerror = () => {
          if (!keepState) stopPlayback();
          setVoiceError("Could not play audio response.");
          resolve();
        };
        audio.play().catch(() => resolve());
      });
    } catch (e) {
      if (controller.signal.aborted) return;
      stopPlayback();
      setVoiceError(e.message || "Speech playback failed.");
    }
  };

  const toggleComposerMic = async () => {
    if (isTranscribing || busy) return;
    setVoiceError("");

    if (isRecording) {
      setIsRecording(false);
      const wavBlob = recorderRef.current?.stop();
      recorderRef.current = null;
      if (!wavBlob) return;
      setIsTranscribing(true);
      try {
        const { transcript } = await transcribeBlob(wavBlob);
        if (transcript) {
          setText((prev) => (prev.trim() ? `${prev.trim()} ${transcript}` : transcript));
        } else {
          setVoiceError("Could not hear speech clearly. Please try again or type.");
        }
      } catch (e) {
        setVoiceError(e.message || "Voice transcription failed. You can type your message.");
      } finally {
        setIsTranscribing(false);
      }
      return;
    }

    try {
      const rec = await createWavRecorder({
        autoStopOnSilence: false,
        onMaxDuration: () => {
          if (recorderRef.current) toggleComposerMic();
        },
      });
      recorderRef.current = rec;
      setIsRecording(true);
    } catch (e) {
      setVoiceError(e.message || "Microphone access failed. You can type your message.");
    }
  };

  const finishVoiceTurn = async () => {
    const wavBlob = recorderRef.current?.stop();
    recorderRef.current = null;
    if (!wavBlob) {
      setVoiceState("idle");
      return;
    }
    const turnStart = performance.now();
    let firstTextLogged = false;
    let firstAudioLogged = false;
    setVoiceState("thinking");
    try {
      const { transcript, detectedLanguage } = await transcribeBlob(wavBlob);
      if (!transcript) {
        setVoiceError("Could not hear speech clearly. Tap the mic to try again or exit to type.");
        setVoiceState("idle");
        return;
      }
      setLastHeard(transcript);

      // Stream Gemini tokens and queue each completed sentence to Gnani TTS in order
      const own = typed[memberId] || [];
      const recentHistory = own.slice(-6).map((m) => ({ from: m.from, text: m.text, language: m.language }));
      add({ from: "me", text: transcript });

      let spokenOffset = 0;
      let pieceNum = 0;
      let ttsChain = Promise.resolve();
      const langHint = ttsLangFor(voiceLang, detectedLanguage);

      const queueSentence = (sentence) => {
        const clean = sentence.trim();
        if (!clean || !voiceModeRef.current) return;
        pieceNum += 1;
        const orderNum = pieceNum;
        ttsChain = ttsChain.then(async () => {
          if (!voiceModeRef.current) return;
          if (!firstAudioLogged) {
            firstAudioLogged = true;
            const t0 = performance.now();
            await playSpeech(clean, "voice-mode", langHint, { keepState: true, orderNum });
            console.info("[Voice] time_to_first_audio_ms:", Math.round(performance.now() - turnStart), "tts_ms:", Math.round(performance.now() - t0));
          } else {
            await playSpeech(clean, "voice-mode", langHint, { keepState: true, orderNum });
          }
        });
      };

      let finalPayload = null;
      let hasEarlyDisplay = false;
      await streamAgent("/api/chat/stream", {
        member_id: ui.memberId,
        text: transcript,
        thread_id: threadId,
        history: recentHistory,
      }, {
        onDisplay: (p) => {
          if (p.display_text) {
            hasEarlyDisplay = true;
            setLastReply(p.display_text);
          }
          if (p.details) setLastDetails(p.details);
        },
        onToken: (accumulated) => {
          if (!firstTextLogged) {
            firstTextLogged = true;
            console.info("[Voice] time_to_first_text_ms:", Math.round(performance.now() - turnStart));
          }
          if (!hasEarlyDisplay) setLastReply(accumulated);
          const slice = accumulated.slice(spokenOffset);
          const { sentences, consumed } = splitCompleteSentences(slice, false);
          sentences.forEach(queueSentence);
          spokenOffset += consumed;
        },
        onComplete: (payload, fullTokenText) => {
          finalPayload = payload;
          const displayText = payload.display_text || payload.reply_text || payload.reply || fullTokenText || "";
          const speechText = payload.speech_text || fullTokenText || displayText;
          const actions = payload.actions || [];
          const replyLang = payload.reply_language || payload.language || detectedLanguage || "";
          if (replyLang) setDetectedLang(replyLang);
          setLastReply(displayText);
          setLastDetails(payload.details || null);
          setLastActions(actions);
          add({ from: "bot", text: displayText, speechText, details: payload.details || null, actions, language: replyLang });
          setEngine(payload.engine || "rules");
          setSuggest(payload.engine === "adk" ? START_ADK : (payload.suggestions || START));

          const remaining = speechText.slice(spokenOffset);
          const { sentences } = splitCompleteSentences(remaining, true);
          sentences.forEach(queueSentence);
        },
      });

      await ttsChain;
      stopPlayback();
      if (!finalPayload) setVoiceState("idle");
    } catch (e) {
      setVoiceError(e.message || "Voice request failed. You can exit to text chat and type.");
      setVoiceState("idle");
    }
  };

  const toggleVoiceModeMic = async () => {
    if (voiceState === "thinking") return;
    setVoiceError("");

    if (voiceState === "speaking") {
      stopPlayback();
      return;
    }

    if (voiceState === "listening") {
      await finishVoiceTurn();
      return;
    }

    try {
      const rec = await createWavRecorder({
        autoStopOnSilence: true,
        silenceMs: 2000,
        onSilence: () => {
          if (recorderRef.current) finishVoiceTurn();
        },
        onMaxDuration: () => {
          if (recorderRef.current) finishVoiceTurn();
        },
      });
      recorderRef.current = rec;
      setLastHeard("");
      setLastReply("");
      setLastDetails(null);
      setLastActions([]);
      setVoiceState("listening");
    } catch (e) {
      setVoiceError(e.message || "Microphone access was denied. Exit to text chat to type.");
      setVoiceState("idle");
    }
  };

  const enterVoiceMode = () => {
    if (isRecording) {
      recorderRef.current?.cancel();
      recorderRef.current = null;
      setIsRecording(false);
    }
    stopPlayback();
    setVoiceError("");
    setVoiceState("idle");
    setVoiceMode(true);
  };

  const exitVoiceMode = () => {
    recorderRef.current?.cancel();
    recorderRef.current = null;
    stopPlayback();
    setVoiceState("idle");
    setVoiceMode(false);
  };

  const add = (m) => setTyped((s) => ({
    ...s, [memberId]: [...(s[memberId] || []), { ...m, t: Date.now() }]
  }));

  const handleGraphEvents = {
    onToken: (value) => setProgress(value ? "Generating response..." : "Working..."),
    onProgress: (value) => setProgress(value),
    onInterrupt: (payload) => {
      setInterrupt(payload);
      setSelectedIds([]);
      setProgress("");
    },
    onComplete: (state, tokens) => {
      setInterrupt(null);
      setProgress("");
      const answer = state.assistant_message || state.booking_result?.message || "";
      if (!tokens?.trim() && answer) add({ from: "bot", text: answer });
      if (state.booking_result) {
        const result = state.booking_result;
        add({
          from: "bot",
          text: `${result.status ? "Booking status: " + result.status.toUpperCase() + "\n" : ""}${result.message || ""}${result.booking_reference ? "\nReference: " + result.booking_reference : ""}`
        });
      }
    },
    onError: (message) => {
      setProgress("");
      add({ from: "bot", text: "Travel agent error: " + message });
    }
  };

  const runGraph = async (message) => {
    setEngine("langgraph");
    setProgress("Connecting to travel agent...");
    await streamAgent("/api/travel-agent/chat", { thread_id: threadId, message }, handleGraphEvents);
  };

  const resumeGraph = async (decision) => {
    if (busy) return;
    setBusy(true);
    setProgress("Processing your approval...");
    try {
      await streamAgent("/api/travel-agent/resume", { thread_id: threadId, decision }, handleGraphEvents);
    } catch (e) {
      add({ from: "bot", text: "Could not submit approval: " + e.message });
    } finally {
      setBusy(false);
      setProgress("");
    }
  };

  const send = async (q, opts = {}) => {
    const msg = (q ?? text).trim();
    if (!msg || busy) return null;
    setText("");
    setBusy(true);
    add({ from: "me", text: msg });
    let resultOut = null;
    try {
      // 1. If an interrupt is pending in UI, treat this message as resume
      if (interrupt) {
        await resumeGraph({ user_message: msg });
        return null;
      }

      // 2. Collect last 4-6 turns for context
      const own = typed[memberId] || [];
      const recentHistory = own.slice(-6).map((m) => ({ from: m.from, text: m.text, language: m.language }));

      // In Voice Mode, call /api/chat directly to skip the word-by-word typing animation delay
      if (opts.direct) {
        setProgress("Waypoint is thinking...");
        const r = await post("/api/chat", { member_id: ui.memberId, text: msg, history: recentHistory });
        const displayText = r.display_text || r.reply_text || r.reply;
        const speechText = r.speech_text || displayText;
        const replyLang = r.reply_language || r.language || "";
        if (replyLang) setDetectedLang(replyLang);
        resultOut = { reply: displayText, display_text: displayText, speech_text: speechText, reply_text: displayText, details: r.details || null, actions: r.actions || [], language: replyLang };
        add({ from: "bot", text: displayText, speechText, details: r.details || null, actions: r.actions || [], language: replyLang });
        setEngine(r.engine || "rules");
        setSuggest(r.engine === "adk" ? START_ADK : (r.suggestions || START));
        return resultOut;
      }

      // 3. Fast stream response from /api/chat/stream for real-time typing
      let streamed = "";
      setProgress("Waypoint is thinking...");
      await streamAgent("/api/chat/stream", {
        member_id: ui.memberId,
        text: msg,
        thread_id: threadId,
        history: recentHistory,
      }, {
        onDisplay: (p) => {
          if (p.display_text) setProgress("Preparing summary...");
        },
        onToken: (t) => {
          streamed = t;
          setProgress("Waypoint is typing...");
        },
        onProgress: (p) => setProgress(p),
        onComplete: (payload, fullTokenText) => {
          const finalReply = payload.display_text || payload.reply_text || payload.reply || fullTokenText || streamed;
          const speechText = payload.speech_text || fullTokenText || finalReply;
          const actions = payload.actions || [];
          const replyLang = payload.reply_language || payload.language || "";
          if (replyLang) setDetectedLang(replyLang);
          resultOut = { reply: finalReply, display_text: finalReply, speech_text: speechText, reply_text: finalReply, details: payload.details || null, actions, language: replyLang };
          add({ from: "bot", text: finalReply, speechText, details: payload.details || null, actions, language: replyLang });
          setEngine(payload.engine || "rules");
          setSuggest(payload.engine === "adk" ? START_ADK : (payload.suggestions || START));
        }
      });
    } catch (e) {
      // Fallback to standard POST /api/chat if streaming drops
      try {
        const own = typed[memberId] || [];
        const recentHistory = own.slice(-6).map((m) => ({ from: m.from, text: m.text, language: m.language }));
        const r = await post("/api/chat", { member_id: ui.memberId, text: msg, history: recentHistory });
        const displayText = r.display_text || r.reply_text || r.reply;
        const speechText = r.speech_text || displayText;
        const replyLang = r.reply_language || r.language || "";
        if (replyLang) setDetectedLang(replyLang);
        resultOut = { reply: displayText, display_text: displayText, speech_text: speechText, reply_text: displayText, details: r.details || null, actions: r.actions || [], language: replyLang };
        add({ from: "bot", text: displayText, speechText, details: r.details || null, actions: r.actions || [], language: replyLang });
        setEngine(r.engine || "rules");
      } catch (err2) {
        const errMsg = "Sorry, I couldn't reach the server. " + e.message;
        resultOut = { reply: errMsg, actions: [] };
        add({ from: "bot", text: errMsg });
      }
    } finally {
      setBusy(false);
      setProgress("");
    }
    return resultOut;
  };

  const toggleOption = (id) => {
    setSelectedIds((old) => old.includes(id) ? old.filter((x) => x !== id) : [...old, id]);
  };

  const approveSelection = () => {
    if (!selectedIds.length) return;
    resumeGraph({
      approved_option_ids: selectedIds,
      user_message: "I selected these options: " + selectedIds.join(", ")
    });
  };

  const categories = [
    ["trains", "Train"],
    ["flights", "Flight"],
    ["hotels", "Hotel"]
  ];

  return (
    <div className="chat">
      <div className="chead">
        <span className="avatar brand lg">W</span>
        <div>
          <b>Waypoint concierge</b>
          <small><i className="dot on"/> {
            engine === "langgraph" ? "LangGraph travel agent"
            : engine === "adk" ? "Gemini · Google ADK agent"
            : engine === "live" ? "Live travel search"
            : engine === "rules" ? "Waypoint rules engine"
            : "watching your trips"
          }</small>
        </div>
        <div className="chead-actions">
          <select
            className="voice-lang-select"
            value={voiceLang}
            onChange={(e) => {
              setVoiceLang(e.target.value);
              setDetectedLang("");
            }}
            aria-label="Voice language"
            title="Select voice language"
          >
            {VOICE_LANGUAGES.map((l) => (
              <option key={l.code} value={l.code}>{l.label}</option>
            ))}
          </select>
          <button
            type="button"
            className="btn sm"
            onClick={voiceMode ? exitVoiceMode : enterVoiceMode}
            title={voiceMode ? "Exit to text chat" : "Switch to full Voice mode"}
          >
            <Icon name={voiceMode ? "chat" : "mic"} size={14} />
            <span style={{ marginLeft: 5 }}>{voiceMode ? "Text chat" : "Voice mode"}</span>
          </button>
          <button
            className="btn sm ghost"
            style={{ fontSize: "11px", opacity: 0.7 }}
            onClick={() => {
              stopPlayback();
              setTyped((prev) => ({ ...prev, [memberId]: [] }));
              setInterrupt(null);
              setSelectedIds([]);
              setLastHeard("");
              setLastReply("");
              setLastActions([]);
            }}
            title="Clear conversation history"
          >
            Clear chat
          </button>
        </div>
      </div>

      {voiceMode ? (
        <div className="voice-screen">
          <div className={"voice-state-pill " + voiceState}>
            {voiceState === "listening" ? "Listening..."
              : voiceState === "thinking" ? "Thinking..."
              : voiceState === "speaking" ? "Speaking..."
              : "Tap mic to speak"}
          </div>

          <div className="voice-orb-wrap">
            <button
              type="button"
              className={"voice-orb " + voiceState}
              onClick={toggleVoiceModeMic}
              disabled={voiceState === "thinking"}
              aria-label={voiceState === "listening" ? "Stop listening" : "Start speaking"}
            >
              <Icon name={voiceState === "listening" ? "stop" : "mic"} size={36} />
            </button>
            <small className="muted">
              {voiceState === "listening"
                ? "Tap again or pause ~2s to send"
                : voiceState === "thinking"
                ? "Transcribing & asking Waypoint..."
                : voiceState === "speaking"
                ? "Playing spoken summary"
                : "Supports Hindi, English, Hinglish & 8 more Indian languages"}
            </small>
          </div>

          {voiceError && (
            <div className="voice-err" role="alert" style={{ width: "100%", maxWidth: 560, margin: 0 }}>
              <span>{voiceError}</span>
              <button type="button" className="btn sm ghost" onClick={() => setVoiceError("")} aria-label="Dismiss voice error">×</button>
            </div>
          )}

          <div className="voice-transcripts">
            {lastHeard && (
              <div className="voice-card">
                <small>You said</small>
                <p>{lastHeard}</p>
              </div>
            )}
            {lastReply && (
              <div className="voice-card">
                <small>Waypoint</small>
                <FormattedText text={lastReply} />
                {lastDetails && <DetailsCard details={lastDetails} />}
                {lastActions.map((a, k) => <ActionCard key={k} a={a} />)}
              </div>
            )}
          </div>

          <div className="voice-controls">
            {voiceState === "speaking" && (
              <button type="button" className="btn sm" onClick={stopPlayback}>
                <Icon name="stop" size={14} /> <span style={{ marginLeft: 5 }}>Stop playback</span>
              </button>
            )}
            <button type="button" className="btn sm ghost" onClick={exitVoiceMode}>
              Exit to text chat
            </button>
          </div>
        </div>
      ) : (
        <>
          <div className="msgs" aria-live="polite">
        {thread.map((m, i) =>
          m.kind === "decision" ? <DecisionBubble key={"d" + m.d.id} d={m.d} /> : (
            <div key={i} className={"bubble " + m.from}>
              {m.from === "bot" && <span className="bic">W</span>}
              <div className="bbody">
                <div className="bhead">
                  <b>{m.from === "bot" ? "Waypoint" : "You"}</b>
                  {m.t > 0 && <small>{ago(new Date(m.t).toISOString())}</small>}
                  {m.from === "bot" && (m.speechText || m.text) && (
                    <button
                      type="button"
                      className={"speak-btn" + (speakingIdx === i ? " playing" : "")}
                      onClick={() => (speakingIdx === i ? stopPlayback() : playSpeech(m.speechText || m.text, i, m.language))}
                      aria-label={speakingIdx === i ? "Stop reading aloud" : "Read reply aloud"}
                      title={speakingIdx === i ? "Stop" : "Listen"}
                    >
                      <Icon name={speakingIdx === i ? "stop" : "volume"} size={13} />
                      <span>{speakingIdx === i ? "Stop" : "Listen"}</span>
                    </button>
                  )}
                </div>
                <FormattedText text={m.text || ""} />
                {m.details && <DetailsCard details={m.details} />}
                {(m.actions || []).map((a, k) => (
                  <ActionCard
                    key={k}
                    a={a}
                    onPrompt={(txt) => {
                      if (voiceMode) playSpeech(txt, "voice-mode", detectedLang);
                    }}
                  />
                ))}
              </div>
            </div>
          )
        )}

        {interrupt?.type === "selection_approval" && (
          <div className="bubble bot">
            <span className="bic">W</span>
            <div className="bbody">
              <div className="bhead"><b>Choose your travel options</b></div>
              <p>{interrupt.message}</p>
              {categories.map(([key, label]) => {
                const options = interrupt.recommendations?.[key] || [];
                if (!options.length) return null;
                return (
                  <div key={key} style={{ marginTop: 12 }}>
                    <b>{label}s</b>
                    {options.map((o) => (
                      <label key={o.option_id} className="opt sm" style={{ display: "flex", gap: 10, alignItems: "flex-start", marginTop: 8, padding: 10, cursor: "pointer" }}>
                        <input type="checkbox" checked={selectedIds.includes(o.option_id)} onChange={() => toggleOption(o.option_id)} />
                        <span style={{ flex: 1 }}>
                          <b>{o.title}</b>
                          <small style={{ display: "block" }}>{o.provider} · {o.departure || ""} {o.arrival ? "→ " + o.arrival : ""}</small>
                          <small style={{ display: "block" }}>{o.duration || ""} · Fit {o.fit_score ?? "–"}%</small>
                        </span>
                        <b>{inr(o.price_inr)}</b>
                      </label>
                    ))}
                  </div>
                );
              })}
              <div className="cta">
                <button className="btn primary sm" disabled={!selectedIds.length || busy} onClick={approveSelection}>
                  Continue with {selectedIds.length} selected
                </button>
              </div>
            </div>
          </div>
        )}

        {interrupt?.type === "payment_approval" && (
          <div className="bubble bot alert">
            <span className="bic">W</span>
            <div className="bbody">
              <div className="bhead"><b>Final payment approval</b></div>
              <p>{interrupt.message}</p>
              {(interrupt.selected_options || []).map((o) => (
                <div key={o.option_id} className="opt sm" style={{ marginTop: 8, padding: 10 }}>
                  <b>{o.title}</b><span> · {o.provider}</span>
                  <b style={{ float: "right" }}>{inr(o.price_inr)}</b>
                </div>
              ))}
              <p><b>Total: {inr(interrupt.total_price_inr)}</b></p>
              <small>Nothing proceeds unless you explicitly approve.</small>
              <div className="cta">
                <button className="btn primary sm" disabled={busy} onClick={() => resumeGraph({
                  approved: true,
                  confirmation_text: `APPROVE ${Number(interrupt.total_price_inr || 0).toFixed(2)} INR`
                })}>Approve exact amount</button>
                <button className="btn sm" disabled={busy} onClick={() => resumeGraph({
                  approved: false,
                  confirmation_text: "User rejected payment/booking."
                })}>Reject</button>
              </div>
            </div>
          </div>
        )}

        {busy && (
          <div className="bubble bot typing" aria-label="Waypoint is typing">
            <img src="/favicon.svg" alt="Waypoint" className="typing-logo"/>
            <span>{progress || "Waypoint is thinking..."}</span>
          </div>
        )}
        <div ref={end} />
      </div>

      {voiceError && (
        <div className="voice-err" role="alert">
          <span>{voiceError}</span>
          <button type="button" className="btn sm ghost" onClick={() => setVoiceError("")} aria-label="Dismiss voice error">×</button>
        </div>
      )}
      <div className="quick">
        {suggest.map((s) => <button key={s} className="chip2" onClick={() => send(s)}>{s}</button>)}
      </div>
      <form className="composer" onSubmit={(e) => { e.preventDefault(); send(); }}>
        <input
          value={text}
          onChange={(e) => setText(e.target.value)}
          placeholder={isRecording ? "Listening... tap mic to stop" : isTranscribing ? "Transcribing..." : "Ask about trips, budget, limits, bookings..."}
          aria-label="Message"
        />
        <button
          type="button"
          className={"mic-btn" + (isRecording ? " recording" : "")}
          onClick={toggleComposerMic}
          disabled={busy || isTranscribing}
          aria-label={isRecording ? "Stop recording" : "Dictate message"}
          title={isRecording ? "Stop recording" : "Speak to type"}
        >
          <Icon name={isRecording ? "stop" : "mic"} size={18} />
        </button>
        <button type="submit" aria-label="Send" disabled={!text.trim() || busy || isRecording}><Icon name="send" size={20} /></button>
      </form>
        </>
      )}
    </div>
  );
}

function DecisionBubble({ d }) {
  const ui = useUI();
  const st = STATUS[d.status] || { label: d.status, tone: "muted" };
  const act = (p) => post(p).catch((e) => ui.toast(e.message));
  return (
    <div className="bubble bot alert">
      <span className="bic"><Icon name={KIND_ICON[d.kind] || "plane"} size={18} /></span>
      <div className="bbody">
        <div className="bhead"><b className={"tl " + st.tone}>{st.label}</b><small>{ago(d.created_at)}</small></div>
        <p>{d.notification}</p>
        {d.status === "NEEDS_APPROVAL" && (
          <div className="cta">
            <button className="btn primary sm" onClick={() => act(`/api/decisions/${d.id}/approve`)}>Approve {inr(d.chosen_amount)}</button>
            <button className="btn sm" onClick={() => act(`/api/decisions/${d.id}/decline`)}>Decline</button>
          </div>
        )}
        {d.status === "FALLBACK_OPTIONS" && (
          <div className="cta col">
            {d.options.map((o, i) => (
              <button key={i} className="opt sm" onClick={() => act(`/api/decisions/${d.id}/choose/${i}`)}>
                <span>{o.label}</span><b>{inr(o.total_cost)}</b>
              </button>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

function renderInlineMd(line) {
  const parts = String(line || "").split(/(\*\*[^*]+\*\*)/g);
  return parts.map((p, idx) =>
    p.startsWith("**") && p.endsWith("**")
      ? <strong key={idx}>{p.slice(2, -2)}</strong>
      : p
  );
}

function FormattedText({ text }) {
  if (!text) return null;
  const lines = String(text).split(/\r?\n/);
  const nodes = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();

    if (!trimmed) {
      i++;
      continue;
    }

    // Markdown table block
    if (trimmed.startsWith("|") && i + 1 < lines.length && /^\|[\s\-:|]+\|?$/.test(lines[i + 1].trim())) {
      const parseRow = (r) => r.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map((c) => c.trim());
      const headers = parseRow(trimmed);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim().startsWith("|")) {
        bodyRows.push(parseRow(lines[i]));
        i++;
      }
      nodes.push(
        <div key={nodes.length} className="md-table-wrap">
          <table className="md-table">
            <thead>
              <tr>{headers.map((h, hi) => <th key={hi}>{h}</th>)}</tr>
            </thead>
            <tbody>
              {bodyRows.map((row, ri) => (
                <tr key={ri}>
                  {headers.map((_, ci) => <td key={ci}>{renderInlineMd(row[ci] ?? "Not available")}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
      continue;
    }

    // Headings
    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      nodes.push(<h4 key={nodes.length} className="md-heading">{renderInlineMd(hMatch[2])}</h4>);
      i++;
      continue;
    }

    // Bullet list
    if (/^[-*•]\s+/.test(trimmed)) {
      const items = [];
      while (i < lines.length && /^[-*•]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*•]\s+/, ""));
        i++;
      }
      nodes.push(
        <ul key={nodes.length} className="md-list">
          {items.map((it, ii) => <li key={ii}>{renderInlineMd(it)}</li>)}
        </ul>
      );
      continue;
    }

    // Note / italic line
    if (trimmed.startsWith("*") && trimmed.endsWith("*") && !trimmed.startsWith("**")) {
      nodes.push(<p key={nodes.length} className="md-note"><em>{trimmed.slice(1, -1)}</em></p>);
      i++;
      continue;
    }

    nodes.push(<p key={nodes.length}>{renderInlineMd(trimmed)}</p>);
    i++;
  }

  return <div className="md-body">{nodes}</div>;
}

function DetailsCard({ details }) {
  if (!details || !details.items?.length) return null;
  return (
    <div className="details-card">
      {details.title && <b className="details-card-title">{details.title}</b>}
      <ul className="details-card-list">
        {details.items.map((item, idx) => (
          <li key={idx} className="details-card-row">
            <div>
              <span>{item.label}</span>
              {item.sub && <small>{item.sub}</small>}
            </div>
            {item.right && <b>{item.right}</b>}
          </li>
        ))}
      </ul>
      {details.note && <small className="details-card-note">{details.note}</small>}
    </div>
  );
}

function ActionCard({ a, onPrompt }) {
  const ui = useUI();
  const [st, setSt] = useState("idle");
  const [rebookOffer, setRebookOffer] = useState(null);
  const confirm = async () => {
    setSt("busy");
    try {
      if (a.type === "switch") {
        await post(`/api/bookings/${a.booking_id}/switch`, { label: a.label });
        setSt("done");
      } else {
        const res = await post("/api/cancel", { trip_id: a.trip_id, booking_id: a.booking_id, reason: a.reason, note: a.note || "" });
        if (res && res.rebook_offer) {
          setRebookOffer(res.rebook_offer);
          setSt("rebook");
          if (onPrompt) {
            const o = res.rebook_offer;
            const promptMsg = o.available
              ? `Would you like to rebook? Your best available rebooking option is ${o.option_label} at price ${Math.round(o.price)} rupees on ${o.date || "the upcoming date"}.`
              : "Would you like to rebook? No available rebooking option was found right now.";
            onPrompt(promptMsg);
          }
        } else {
          setSt("done");
        }
      }
    } catch (e) { ui.toast(e.message); setSt("idle"); }
  };
  if (st === "rebook" && rebookOffer) {
    return <RebookOffer initialOffer={rebookOffer} compact onDone={() => setSt("done")} />;
  }
  return (
    <div className={"acard " + (a.warn ? "warn" : "")}>
      <b>{a.title}</b>
      <p>{a.detail}</p>
      {a.type === "cancel" && a.items && a.items.length > 1 && (
        <ul>{a.items.map((i) => <li key={i.booking_id}><span>{i.label}</span><b>{inr(i.refund)}</b></li>)}</ul>
      )}
      {st === "done" ? <small className="tagline good">Done. I sent you the confirmation.</small>
        : st === "no" ? <small className="muted">Okay, left as it is.</small>
        : (
          <div className="cta">
            <button className={"btn sm " + (a.type === "cancel" ? "danger" : "primary")} disabled={st === "busy"} onClick={confirm}>{a.confirm}</button>
            <button className="btn sm" disabled={st === "busy"} onClick={() => setSt("no")}>Not now</button>
          </div>
        )}
    </div>
  );
}
