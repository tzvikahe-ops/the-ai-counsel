// Microphone recording helpers for the chat composer's voice input.
// Browsers record in different containers (webm/opus on Chrome, mp4/aac on
// Safari), so the recording is decoded and re-encoded as 16 kHz mono WAV,
// which every transcription backend accepts and is small enough to upload.

const TARGET_SAMPLE_RATE = 16000;
const PREFERRED_MIME_TYPES = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/webm', 'audio/ogg;codecs=opus'];

export function getVoiceSupportProblem() {
    if (typeof window === 'undefined') return 'unsupported';
    if (!window.isSecureContext) return 'needsHttps';
    if (!navigator.mediaDevices?.getUserMedia || typeof window.MediaRecorder === 'undefined') return 'unsupported';
    return null;
}

function pickMimeType() {
    if (typeof MediaRecorder.isTypeSupported !== 'function') return '';
    return PREFERRED_MIME_TYPES.find((type) => MediaRecorder.isTypeSupported(type)) || '';
}

// Collect audio in short slices so the recording so far can be transcribed
// while the user is still talking (live text).
const CHUNK_MS = 250;

// Starts recording right away. Resolves to { snapshot, stop, cancel }:
// snapshot() returns the audio recorded so far as a Blob (or null), stop()
// resolves to the whole recording, cancel() discards everything.
export async function startRecording() {
    const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    const mimeType = pickMimeType();
    let recorder;
    try {
        recorder = new MediaRecorder(stream, mimeType ? { mimeType } : undefined);
    } catch (err) {
        stream.getTracks().forEach((track) => track.stop());
        throw err;
    }
    const chunks = [];
    recorder.ondataavailable = (event) => {
        if (event.data && event.data.size > 0) chunks.push(event.data);
    };
    const releaseMic = () => stream.getTracks().forEach((track) => track.stop());
    recorder.start(CHUNK_MS);

    return {
        snapshot: () => (chunks.length ? new Blob(chunks, { type: recorder.mimeType || mimeType }) : null),
        stop: () => new Promise((resolve, reject) => {
            if (recorder.state === 'inactive') {
                releaseMic();
                resolve(new Blob(chunks, { type: recorder.mimeType || mimeType }));
                return;
            }
            recorder.onstop = () => {
                releaseMic();
                resolve(new Blob(chunks, { type: recorder.mimeType || mimeType }));
            };
            recorder.onerror = (event) => {
                releaseMic();
                reject(event.error || new Error('Recording failed'));
            };
            recorder.stop();
        }),
        cancel: () => {
            recorder.ondataavailable = null;
            recorder.onstop = null;
            if (recorder.state !== 'inactive') recorder.stop();
            releaseMic();
        },
    };
}

function decodeAudio(context, arrayBuffer) {
    // Older Safari only supports the callback form of decodeAudioData.
    return new Promise((resolve, reject) => {
        const maybePromise = context.decodeAudioData(arrayBuffer, resolve, reject);
        if (maybePromise && typeof maybePromise.then === 'function') {
            maybePromise.then(resolve, reject);
        }
    });
}

function encodeWav(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const writeString = (offset, text) => {
        for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
    };
    writeString(0, 'RIFF');
    view.setUint32(4, 36 + samples.length * 2, true);
    writeString(8, 'WAVE');
    writeString(12, 'fmt ');
    view.setUint32(16, 16, true); // PCM chunk size
    view.setUint16(20, 1, true); // PCM format
    view.setUint16(22, 1, true); // mono
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true); // byte rate
    view.setUint16(32, 2, true); // block align
    view.setUint16(34, 16, true); // bits per sample
    writeString(36, 'data');
    view.setUint32(40, samples.length * 2, true);
    let offset = 44;
    for (let i = 0; i < samples.length; i += 1, offset += 2) {
        const s = Math.max(-1, Math.min(1, samples[i]));
        view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
    }
    return new Blob([buffer], { type: 'audio/wav' });
}

// The server's name for a browser recording's container, or null.
export function recordingFormat(blob) {
    const type = (blob?.type || '').toLowerCase();
    if (type.includes('webm')) return 'webm';
    if (type.includes('mp4') || type.includes('aac') || type.includes('m4a')) return 'mp4';
    if (type.includes('ogg')) return 'ogg';
    return null;
}

export function blobToBase64(blob) {
    return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result).split(',', 2)[1] || '');
        reader.onerror = () => reject(reader.error);
        reader.readAsDataURL(blob);
    });
}

// Converts a recorded Blob into { base64, durationSeconds } of 16 kHz mono WAV.
export async function recordingToWav(blob) {
    const AudioContextClass = window.AudioContext || window.webkitAudioContext;
    const context = new AudioContextClass();
    let decoded;
    try {
        decoded = await decodeAudio(context, await blob.arrayBuffer());
    } finally {
        context.close?.();
    }
    const frameCount = Math.max(1, Math.ceil(decoded.duration * TARGET_SAMPLE_RATE));
    const offline = new OfflineAudioContext(1, frameCount, TARGET_SAMPLE_RATE);
    const source = offline.createBufferSource();
    source.buffer = decoded;
    source.connect(offline.destination);
    source.start();
    const rendered = await offline.startRendering();
    const wav = encodeWav(rendered.getChannelData(0), TARGET_SAMPLE_RATE);
    return { base64: await blobToBase64(wav), durationSeconds: decoded.duration };
}
