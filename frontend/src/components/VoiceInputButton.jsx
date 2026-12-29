import { useEffect, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { api } from '../api';
import { getVoiceSupportProblem, recordingToWav, startRecording } from '../utils/voiceRecording';
import './VoiceInputButton.css';

const MAX_RECORDING_SECONDS = 300;
const MIN_RECORDING_SECONDS = 0.6;
const ERROR_VISIBLE_MS = 6000;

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

// onStatusChange receives 'idle' | 'starting' | 'recording' | 'transcribing' so the
// composer can make room for the recording strip and block sending meanwhile.
export default function VoiceInputButton({ onTranscript, onStatusChange, disabled = false }) {
    const { t, i18n } = useTranslation();
    const [status, setStatus] = useState('idle'); // idle | starting | recording | transcribing
    const [elapsed, setElapsed] = useState(0);
    const [errorKey, setErrorKey] = useState(null);
    const recordingRef = useRef(null);
    const timerRef = useRef(null);
    const startedAtRef = useRef(0);
    const mountedRef = useRef(true);
    // The auto-stop timer calls finish() from an old render, so read the
    // latest callback through a ref.
    const onTranscriptRef = useRef(onTranscript);
    useEffect(() => {
        onTranscriptRef.current = onTranscript;
    }, [onTranscript]);

    useEffect(() => {
        onStatusChange?.(status);
    }, [status, onStatusChange]);

    useEffect(() => {
        mountedRef.current = true;
        return () => {
            mountedRef.current = false;
            clearInterval(timerRef.current);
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

    const finish = async () => {
        const recording = recordingRef.current;
        if (!recording) return;
        recordingRef.current = null;
        stopTimer();
        setStatus('transcribing');
        try {
            const blob = await recording.stop();
            const { base64, durationSeconds } = await recordingToWav(blob);
            if (durationSeconds < MIN_RECORDING_SECONDS) {
                throw Object.assign(new Error('too short'), { code: 'too_short' });
            }
            const language = (i18n.resolvedLanguage || i18n.language || 'he').startsWith('he') ? 'he' : 'en';
            const result = await api.transcribeAudio(base64, language);
            if (!mountedRef.current) return;
            const text = (result.text || '').trim();
            if (text) {
                onTranscriptRef.current(text);
            } else {
                setErrorKey('voiceInput.nothingHeard');
            }
        } catch (err) {
            if (mountedRef.current) setErrorKey(SERVER_ERROR_KEYS[err?.code] || 'voiceInput.failed');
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
            startedAtRef.current = Date.now();
            setElapsed(0);
            setStatus('recording');
            timerRef.current = setInterval(() => {
                const seconds = (Date.now() - startedAtRef.current) / 1000;
                setElapsed(seconds);
                if (seconds >= MAX_RECORDING_SECONDS) finish();
            }, 250);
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
        recordingRef.current?.cancel();
        recordingRef.current = null;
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
                    <span className="voice-input__status">
                        <span className="voice-input__dot" aria-hidden="true" />
                        <span className="voice-input__status-label">{t('voiceInput.recording')}</span>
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
