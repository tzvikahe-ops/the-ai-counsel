import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../api';
import {
    blobToBase64,
    getVoiceSupportProblem,
    recordingFormat,
    recordingToWav,
    startRecording,
} from '../utils/voiceRecording';
import './VoiceInputButton.css';

const MAX_RECORDING_SECONDS = 300;
const MIN_RECORDING_SECONDS = 0.6;
const ERROR_VISIBLE_MS = 6000;
// Live text: while recording, the audio so far is re-transcribed and shown in
// the textarea. One request at a time; a new one starts as soon as the
// previous returns and there is new audio. With the local engine (Whisper on
// this machine's GPU, ~0.4 s per draft) it updates several times a second;
// through the cloud it is slower and the uploads are bigger (WAV).
const LIVE = {
    local: { firstAfter: 0.4, maxSeconds: MAX_RECORDING_SECONDS },
    cloud: { firstAfter: 1.2, maxSeconds: 120 },
};
const LIVE_TICK_MS = 200;

// Asked once per page load; the request also starts loading the local model.
let enginePromise = null;
function getEngine() {
    if (!enginePromise) {
        enginePromise = api.getTranscribeEngine().catch(() => {
            enginePromise = null;
            return { local: false, accepts_compressed: false };
        });
    }
    return enginePromise;
}

const SERVER_ERROR_KEYS = {
    needs_key: 'voiceInput.needsKey',
    too_long: 'voiceInput.tooLong',
    too_short: 'voiceInput.tooShort',
    timeout: 'voiceInput.timeout',
};

function formatElapsed(seconds) {
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `${m}:${String(s).padStart(2, '0')}`;
}

function MicIcon() {
    return (
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
            <rect x="9" y="3" width="6" height="11" rx="3" />
            <path d="M5 11a7 7 0 0 0 14 0" />
            <path d="M12 18v3" />
        </svg>
    );
}

// Callbacks for the composer:
// - onRecordingStart(): remember the text that was in the box before recording.
// - onTranscriptUpdate(text): show `text` after that remembered text. Called
//   with live drafts while recording, then once with the final transcript.
// - onRecordingCancel(): put the box back the way it was.
// - onStatusChange('idle' | 'starting' | 'recording' | 'transcribing').
export default function VoiceInputButton({
    onRecordingStart,
    onTranscriptUpdate,
    onRecordingCancel,
    onStatusChange,
    disabled = false,
}) {
    const { t, i18n } = useTranslation();
    const [status, setStatus] = useState('idle');
    const [elapsed, setElapsed] = useState(0);
    const [errorKey, setErrorKey] = useState(null);
    const recordingRef = useRef(null);
    const timerRef = useRef(null);
    const startedAtRef = useRef(0);
    const mountedRef = useRef(true);
    const liveRef = useRef({ inflight: false, lastSize: 0, lastText: '', abort: null });
    const engineRef = useRef({ local: false, accepts_compressed: false });
    // Timers call these from an old render, so read the latest via refs.
    const callbacksRef = useRef({ onRecordingStart, onTranscriptUpdate, onRecordingCancel });
    useEffect(() => {
        callbacksRef.current = { onRecordingStart, onTranscriptUpdate, onRecordingCancel };
    }, [onRecordingStart, onTranscriptUpdate, onRecordingCancel]);

    useEffect(() => {
        onStatusChange?.(status);
    }, [status, onStatusChange]);

    useEffect(() => {
        mountedRef.current = true;
        getEngine().then((engine) => {
            engineRef.current = engine;
        });
        return () => {
            mountedRef.current = false;
            clearInterval(timerRef.current);
            liveRef.current.abort?.abort();
            recordingRef.current?.cancel();
            recordingRef.current = null;
        };
    }, []);

    useEffect(() => {
        if (!errorKey) return undefined;
        const id = setTimeout(() => setErrorKey(null), ERROR_VISIBLE_MS);
        return () => clearTimeout(id);
    }, [errorKey]);

    const stopTimer = () => {
        clearInterval(timerRef.current);
        timerRef.current = null;
    };

    const language = () => ((i18n.resolvedLanguage || i18n.language || 'he').startsWith('he') ? 'he' : 'en');

    const usesLocalEngine = () => {
        const engine = engineRef.current;
        return Boolean(engine.local && (engine.local_languages || []).includes(language()));
    };

    // Send the browser's own compressed recording when the server can decode
    // it (much smaller uploads); otherwise convert to WAV here.
    const encodeForUpload = async (blob) => {
        const format = engineRef.current.accepts_compressed ? recordingFormat(blob) : null;
        if (format) return { base64: await blobToBase64(blob), format, durationSeconds: null };
        const wav = await recordingToWav(blob);
        return { ...wav, format: 'wav' };
    };

    const stopLive = () => {
        liveRef.current.abort?.abort();
        liveRef.current.abort = null;
        liveRef.current.inflight = false;
    };

    const requestLiveText = async (recording) => {
        const live = liveRef.current;
        const blob = recording.snapshot();
        if (!blob || blob.size === live.lastSize) return;
        live.inflight = true;
        live.lastSize = blob.size;
        const controller = new AbortController();
        live.abort = controller;
        try {
            const { base64, format } = await encodeForUpload(blob);
            const result = await api.transcribeAudio(base64, language(), { partial: true, signal: controller.signal, format });
            const text = (result.text || '').trim();
            // Drop drafts that arrive after the user stopped or cancelled.
            if (text && mountedRef.current && recordingRef.current === recording) {
                live.lastText = text;
                callbacksRef.current.onTranscriptUpdate(text);
            }
        } catch {
            // A missed draft is fine: the next one or the final transcript covers it.
        } finally {
            if (live.abort === controller) {
                live.abort = null;
                live.inflight = false;
            }
        }
    };

    const finish = async () => {
        const recording = recordingRef.current;
        if (!recording) return;
        recordingRef.current = null;
        stopTimer();
        stopLive();
        const draft = liveRef.current.lastText;
        setStatus('transcribing');
        try {
            const blob = await recording.stop();
            const { base64, format, durationSeconds } = await encodeForUpload(blob);
            const recordedSeconds = (Date.now() - startedAtRef.current) / 1000;
            if ((durationSeconds ?? recordedSeconds) < MIN_RECORDING_SECONDS) {
                throw Object.assign(new Error('too short'), { code: 'too_short' });
            }
            const result = await api.transcribeAudio(base64, language(), { format });
            if (!mountedRef.current) return;
            const text = (result.text || '').trim();
            if (text) {
                callbacksRef.current.onTranscriptUpdate(text);
            } else if (!draft) {
                setErrorKey('voiceInput.nothingHeard');
            }
        } catch (err) {
            // Keep the live draft if there is one; only complain when nothing landed.
            if (mountedRef.current && !draft) {
                setErrorKey(SERVER_ERROR_KEYS[err?.code] || 'voiceInput.failed');
            }
        } finally {
            if (mountedRef.current) setStatus('idle');
        }
    };

    const begin = async () => {
        setErrorKey(null);
        const problem = getVoiceSupportProblem();
        if (problem) {
            setErrorKey(problem === 'needsHttps' ? 'voiceInput.needsHttps' : 'voiceInput.unsupported');
            return;
        }
        setStatus('starting');
        try {
            const recording = await startRecording();
            if (!mountedRef.current) {
                recording.cancel();
                return;
            }
            recordingRef.current = recording;
            liveRef.current = { inflight: false, lastSize: 0, lastText: '', abort: null };
            callbacksRef.current.onRecordingStart?.();
            startedAtRef.current = Date.now();
            setElapsed(0);
            setStatus('recording');
            timerRef.current = setInterval(() => {
                const seconds = (Date.now() - startedAtRef.current) / 1000;
                setElapsed(seconds);
                if (seconds >= MAX_RECORDING_SECONDS) {
                    finish();
                    return;
                }
                const live = usesLocalEngine() ? LIVE.local : LIVE.cloud;
                if (
                    seconds >= live.firstAfter
                    && seconds <= live.maxSeconds
                    && !liveRef.current.inflight
                    && recordingRef.current === recording
                ) {
                    requestLiveText(recording);
                }
            }, LIVE_TICK_MS);
        } catch (err) {
            const name = err?.name;
            if (name === 'NotAllowedError' || name === 'SecurityError') setErrorKey('voiceInput.permissionDenied');
            else if (name === 'NotFoundError' || name === 'OverconstrainedError') setErrorKey('voiceInput.noMicrophone');
            else setErrorKey('voiceInput.unsupported');
            setStatus('idle');
        }
    };

    const cancel = () => {
        stopTimer();
        stopLive();
        recordingRef.current?.cancel();
        recordingRef.current = null;
        callbacksRef.current.onRecordingCancel?.();
        setStatus('idle');
    };

    const isRecording = status === 'recording';
    const isTranscribing = status === 'transcribing';

    let label = t('voiceInput.record');
    if (isRecording) label = t('voiceInput.stop');
    else if (isTranscribing) label = t('voiceInput.transcribing');

    return (
        <div className={`voice-input${isRecording ? ' voice-input--recording' : ''}`}>
            {isRecording && (
                <>
                    <span className="voice-input__status" title={t('voiceInput.recording')}>
                        <span className="voice-input__dot" aria-hidden="true" />
                        <span className="voice-input__timer ltr" aria-live="off">{formatElapsed(elapsed)}</span>
                    </span>
                    <button
                        type="button"
                        className="voice-input__cancel"
                        onClick={cancel}
                        title={t('voiceInput.cancel')}
                        aria-label={t('voiceInput.cancel')}
                    >
                        ✕
                    </button>
                </>
            )}
            <button
                type="button"
                className={`voice-input__button${isRecording ? ' voice-input__button--recording' : ''}${isTranscribing ? ' voice-input__button--busy' : ''}`}
                onClick={isRecording ? finish : begin}
                disabled={(disabled && !isRecording) || status === 'starting' || isTranscribing}
                title={label}
                aria-label={label}
                aria-pressed={isRecording}
            >
                {isTranscribing ? (
                    <span className="voice-input__spinner" aria-hidden="true" />
                ) : isRecording ? (
                    <span className="voice-input__stop-square" aria-hidden="true" />
                ) : (
                    <MicIcon />
                )}
            </button>
            {errorKey && (
                <div className="voice-input__error" role="alert" onClick={() => setErrorKey(null)}>
                    {t(errorKey)}
                </div>
            )}
        </div>
    );
}
