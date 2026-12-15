# -*- coding: utf-8 -*-
"""
pepper_qa_game.py  --  "Ask Pepper" question & answer game

The player asks Pepper a question out loud; Pepper thinks with an AI model
(the HCTL server) and answers back with its own voice:

    1. Pepper invites the player to ask a question.
    2. It records the question and transcribes it (HCTL speech-to-text API).
    3. It sends the question to the AI chat model (HCTL /v1/chat/completions).
    4. Pepper speaks the answer out loud.
    5. Next question -- until you stop it with Ctrl+C.

Runs in the Python 2.7 (32-bit) 'pepper' conda environment.
The server token is read from the HCTL_TOKEN environment variable.

Examples:
    python pepper_qa_game.py                 # auto-find Pepper, English
    python pepper_qa_game.py --lang de        # German
    python pepper_qa_game.py -r 1             # play a single round
"""

import os
import re
import sys
import json
import time
import wave
import array
import audioop
import argparse
import subprocess

import qi
import requests

from pepper_echo import (record_audio, download_audio, transcribe,
                         STT_BASE_URL, BASE_URL_ENV_VAR, TOKEN_ENV_VAR,
                         PEPPER_PW_ENV_VAR)
from pepper_parrot_game import (find_pepper, show_on_tablet, show_listening,
                                show_thinking, set_eyes, read_mem_int,
                                STOP_KEY, EXIT_KEY, HOTSPOT_SUBNET)

# HCTL chat model (OpenAI-compatible endpoint on the same server).
# The powerful gpt-oss-120b is reachable through Open WebUI's /openai router.
CHAT_API_URL = STT_BASE_URL + '/openai/chat/completions'
CHAT_MODEL = 'openai/gpt-oss-120b'

PHRASES = {
    'en': {
        'tts': 'English',
        'system': ('You are Pepper, a friendly educational robot. '
                   'The question was transcribed automatically from speech, '
                   'often from a child, so it may contain recognition errors: '
                   'answer the most likely intended question. '
                   'Answer the question in at most two short sentences. '
                   'Answer in English.'),
        'welcome': 'Ask me a question, and I will answer!',
        'prompt': 'What is your question? Ask after the beep.',
        'next': 'Next question?',
        'filler': 'Hmm.',
        'listening': u'Listening...',
        'thinking_txt': u'Thinking...',
        'stop_btn': u'STOP',
        'exit_btn': u'EXIT',
        'thinking': 'Let me think.',
        'nothing': "Sorry, I could not hear you. Could you please repeat your question?",
        'hint': 'Please wait for the beep, then speak clearly and close to me.',
        'error': 'Sorry, I could not reach my brain right now.',
        'goodbye': 'Thanks for the questions! Goodbye.',
    },
    'de': {
        'tts': 'German',
        'system': ('Du bist Pepper, ein freundlicher Roboter fuer die Lehre. '
                   'Die Frage wurde automatisch aus gesprochener Sprache '
                   'transkribiert, oft von einem Kind, und kann Erkennungsfehler '
                   'enthalten: beantworte die wahrscheinlich gemeinte Frage. '
                   'Beantworte die Frage in hoechstens zwei kurzen Saetzen. '
                   'Antworte auf Deutsch.'),
        'welcome': 'Stell mir eine Frage, und ich antworte!',
        'prompt': 'Was ist deine Frage? Frag nach dem Ton.',
        'next': 'Naechste Frage?',
        'filler': 'Hmm.',
        'listening': u'Ich hoere zu...',
        'thinking_txt': u'Ich denke nach...',
        'stop_btn': u'STOPP',
        'exit_btn': u'ENDE',
        'thinking': 'Lass mich nachdenken.',
        'nothing': 'Entschuldigung, ich konnte dich nicht hoeren. Kannst du deine Frage bitte wiederholen?',
        'hint': 'Bitte warte auf den Ton und sprich dann deutlich und nah bei mir.',
        'error': 'Entschuldigung, ich konnte mein Gehirn gerade nicht erreichen.',
        'goodbye': 'Danke fuer die Fragen! Auf Wiedersehen.',
    },
}


def relaunch_kiosk_menu(ip):
    """Spawn the tablet menu (kiosk) so the player returns to game selection.

    Called when the tablet EXIT button was tapped and this game was NOT
    already launched by the kiosk (e.g. started directly from the PC admin
    panel) -- in that case nothing else would bring the game-picker screen
    back, so this game brings it back itself before it exits. If the kiosk
    IS the parent (args.kiosk), it already re-shows the menu on its own once
    this process ends, so we skip spawning a second one.
    """
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        cmd = [sys.executable, os.path.join(here, 'pepper_kiosk.py'), '-ip', ip]
        subprocess.Popen(cmd, cwd=here)
    except Exception as err:
        print('could not bring back the tablet menu (%s)' % err)


# Phrases Whisper tends to invent on silence / background noise. A transcript
# that is exactly one of these is treated as "not heard".
HALLUCINATIONS = set([
    u'you', u'thank you', u'thanks', u'thank you very much', u'bye', u'bye bye',
    u'thanks for watching', u'thank you for watching', u'thank you so much',
    u'please subscribe', u'subtitles by the amara org community',
    u'danke', u'vielen dank', u'tschuss', u'untertitel im auftrag des zdf',
    u'untertitel der amara org community', u'okay', u'ok', u'so', u'um', u'uh',
])


def is_hallucination(text):
    norm = re.sub(r'[^\w ]+', u'', (text or u'').lower(), flags=re.UNICODE)
    norm = u' '.join(norm.split())
    return norm in HALLUCINATIONS


def record_question(session, remote_audio_path, poll_fn=None, max_s=10.0,
                    no_speech_s=5.0, end_silence_s=1.0, warmup=0.5):
    """Record from Pepper's mics and stop as soon as the speaker is done.

    Instead of a fixed-length recording, Pepper's front-mic energy is polled:
    the noise floor is measured during the warm-up, speech starts when the
    energy stays above a threshold, and recording ends after 'end_silence_s'
    of quiet (or after 'no_speech_s' if nobody spoke, or at 'max_s').

    Returns a dict: aborted (STOP/EXIT tapped), speech (True if speech was
    detected), seg (start, end) seconds of speech within the recording, and
    floor/thresh/peak energies for tuning.
    """
    recorder = session.service('ALAudioRecorder')
    try:
        audio_dev = session.service('ALAudioDevice')
        audio_dev.enableEnergyComputation()
        energy = audio_dev.getFrontMicEnergy
        energy()
    except Exception as err:
        print('note: mic energy unavailable (%s), using fixed 6 s recording' % err)
        energy = None

    recorder.stopMicrophonesRecording()
    # all four mics: a single directly-recorded channel comes out quieter
    recorder.startMicrophonesRecording(remote_audio_path, 'wav', 16000, [1, 1, 1, 1])
    t0 = time.time()
    noise = []
    while time.time() - t0 < warmup:
        if energy:
            noise.append(energy())
        time.sleep(0.05)
    try:
        session.service('ALAudioPlayer').playSine(1000, 25, 0, 0.15)
    except Exception:
        pass
    t_go = time.time() - t0
    print('recording -- speak now ...')

    floor = sorted(noise)[len(noise) // 2] if noise else 0
    thresh = max(floor * 2.0, floor + 300)
    start = last = None
    above = 0
    peak = 0
    aborted = False
    while True:
        now = time.time() - t0
        if poll_fn is not None and poll_fn():
            aborted = True
            break
        if energy is None:
            if now - t_go >= 6.0:
                break
        else:
            e = energy()
            peak = max(peak, e)
            if now > t_go + 0.25 and e > thresh:   # skip the beep itself
                above += 1
                if above >= 2:                      # sustained, not a click
                    if start is None:
                        start = now - 0.1
                    last = now
            else:
                above = 0
            if start is None and now - t_go > no_speech_s:
                break
            if start is not None and now - last > end_silence_s:
                if last - start < 0.4:
                    # a short bang/click, not a question: keep waiting
                    start = last = None
                else:
                    break
        if now - t_go > max_s:
            break
        time.sleep(0.05)
    recorder.stopMicrophonesRecording()
    speech = energy is None or start is not None
    seg = (start, last) if start is not None else None
    print('recording finished after %.1f s (speech=%s, floor=%d, thresh=%d, peak=%d)'
          % (time.time() - t0, speech, floor, thresh, peak))
    return {'aborted': aborted, 'speech': speech, 'seg': seg,
            'floor': floor, 'thresh': thresh, 'peak': peak}


def speech_mono_wav(local_path, seg=None, pad_before=0.4, pad_after=0.5):
    """Keep the loudest channel, cut to the speech segment, write a mono wav.

    Trimming the leading/trailing silence makes the transcription faster and
    stops Whisper from inventing words in the quiet parts.
    """
    w = wave.open(local_path, 'rb')
    nch, sw, fr = w.getnchannels(), w.getsampwidth(), w.getframerate()
    raw = w.readframes(w.getnframes())
    w.close()
    samples = array.array('h')
    samples.fromstring(raw)
    chans = [samples[c::nch] for c in range(nch)] if nch > 1 else [samples]
    if seg:
        a = max(0, int((seg[0] - pad_before) * fr))
        b = int((seg[1] + pad_after) * fr)
        chans = [ch[a:b] for ch in chans]
    best = max(chans, key=lambda ch: audioop.rms(ch.tostring(), sw) if len(ch) else 0)
    mono_path = local_path[:-4] + '_mono.wav'
    out = wave.open(mono_path, 'wb')
    out.setnchannels(1); out.setsampwidth(sw); out.setframerate(fr)
    out.writeframes(best.tostring())
    out.close()
    return mono_path


def clean_answer(text):
    """Strip any leaked chain-of-thought so Pepper only speaks the final answer.

    gpt-oss normally puts its reasoning in a separate 'reasoning' field, but if
    a '<think>...</think>' block (or a leading 'analysis'/'final' marker) leaks
    into the content we remove it, otherwise Pepper would read its own thinking.
    """
    if not text:
        return u''
    text = re.sub(r'(?is)<think>.*?</think>', u'', text)
    text = re.sub(r'(?is)<think>.*$', u'', text)          # unterminated block
    # harmony-style channel markers, if any slip through
    text = re.sub(r'(?is)^\s*analysis.*?(?:final|assistantfinal)[:>]?\s*', u'', text)
    return text.strip()


def ask_llm(question, token, system_prompt):
    """Send the question to the HCTL chat model and return the answer text."""
    print('asking the AI model (%s) ...' % CHAT_MODEL)
    headers = {'Authorization': 'Bearer ' + token,
               'Content-Type': 'application/json'}
    payload = {
        'model': CHAT_MODEL,
        'messages': [
            {'role': 'system', 'content': system_prompt},
            {'role': 'user', 'content': question},
        ],
        'stream': False,
        'temperature': 0.7,
        'max_tokens': 200,
        'reasoning_effort': 'low',      # short answers, ~2x faster
    }
    response = requests.post(CHAT_API_URL, headers=headers,
                             data=json.dumps(payload), timeout=90)
    if response.status_code != 200:
        raise RuntimeError('chat API %d: %s' % (response.status_code,
                                                response.text[:200]))
    message = response.json()['choices'][0]['message']
    answer = clean_answer(message.get('content') or u'')
    if not answer:
        # the model returned only reasoning / an empty answer
        raise RuntimeError('empty answer from chat model')
    print('answer: %s' % answer.encode('utf-8'))
    return answer


def main():
    parser = argparse.ArgumentParser(description='Ask-Pepper question & answer game.')
    parser.add_argument('-ip', '--ip', type=str, default='192.168.137.214',
                        help='IP of Pepper (auto-detected if this one is down)')
    parser.add_argument('-port', '--port', type=int, default=9559)
    parser.add_argument('-ssh_port', '--ssh_port', type=int, default=22)
    parser.add_argument('-u', '--username', type=str, default='nao')
    parser.add_argument('-p', '--password', type=str,
                        default=os.environ.get(PEPPER_PW_ENV_VAR),
                        help='Pepper ssh password (or set %s)' % PEPPER_PW_ENV_VAR)
    parser.add_argument('-d', '--duration', type=int, default=6,
                        help='typical question length in seconds; recording '
                             'stops early when the player goes quiet and is '
                             'capped at duration + 4 s')
    parser.add_argument('--end_silence', type=float, default=1.0,
                        help='seconds of quiet that end a question')
    parser.add_argument('-l', '--lang', type=str, default='en',
                        choices=['en', 'de'], help='game language: en or de')
    parser.add_argument('-r', '--rounds', type=int, default=0,
                        help='number of questions (0 = endless until Ctrl+C)')
    parser.add_argument('-ra', '--remote_audio_path', type=str,
                        default='/home/nao/recording.wav')
    parser.add_argument('-la', '--local_audio_path', type=str,
                        default='./recording.wav')
    parser.add_argument('--kiosk', action='store_true',
                        help='internal: set when launched by the tablet kiosk menu '
                             '(so EXIT does not spawn a second kiosk process)')
    args = parser.parse_args()

    if not STT_BASE_URL:
        print('ERROR: set the %s environment variable first.' % BASE_URL_ENV_VAR)
        print('  Windows:  set %s=https://your-open-webui-server'
              % BASE_URL_ENV_VAR)
        sys.exit(1)
    token = os.environ.get(TOKEN_ENV_VAR)
    if not token:
        print('ERROR: set the %s environment variable first.' % TOKEN_ENV_VAR)
        sys.exit(1)
    if not args.password:
        print('ERROR: set the %s environment variable, or pass -p <password>.'
              % PEPPER_PW_ENV_VAR)
        sys.exit(1)

    ph = PHRASES[args.lang]

    ip = find_pepper(args.ip)
    if not ip:
        print('could not find Pepper on the %s.x network.' % HOTSPOT_SUBNET)
        sys.exit(1)

    session = qi.Session()
    try:
        session.connect('tcp://%s:%d' % (ip, args.port))
    except RuntimeError:
        print('cannot connect to Pepper at %s:%d' % (ip, args.port))
        sys.exit(1)
    print('connected to Pepper at %s:%d' % (ip, args.port))

    tts = session.service('ALTextToSpeech')
    tts.setLanguage(ph['tts'])
    try:
        memory = session.service('ALMemory')
        memory.insertData(STOP_KEY, 0)
        memory.insertData(EXIT_KEY, 0)
    except Exception:
        memory = None
    base_stop = read_mem_int(memory, STOP_KEY)
    base_exit = read_mem_int(memory, EXIT_KEY)

    def quit_requested():
        return (read_mem_int(memory, STOP_KEY) > base_stop or
                read_mem_int(memory, EXIT_KEY) > base_exit)

    # shared ssh/sftp for optional tablet display
    sftp_info = None
    try:
        import paramiko
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(ip, args.ssh_port, args.username, args.password, timeout=10)
        sftp_info = (ssh, ssh.open_sftp())
    except Exception as err:
        print('note: tablet uploads disabled (%s)' % err)

    tts.say(ph['welcome'])

    rounds = 0
    misses = 0
    quit_game = False
    try:
        while not quit_game and (args.rounds == 0 or rounds < args.rounds):
            rounds += 1
            print('\n=== question %d ===' % rounds)
            if quit_requested():
                quit_game = True
                break
            # tell the player -- on the tablet and with blue eyes -- to speak now
            if sftp_info:
                show_listening(session, sftp_info, ph['listening'],
                               ph['stop_btn'], ph['exit_btn'])
            # full spoken prompt only the first time, then a short one
            tts.say(ph['prompt'] if rounds == 1 else ph['next'])
            set_eyes(session, 0x0000FF)
            t_round = time.time()
            # stops as soon as the player has finished speaking; poll_fn lets
            # the tablet STOP/EXIT buttons interrupt it immediately
            rec = record_question(session, args.remote_audio_path,
                                  poll_fn=quit_requested,
                                  max_s=max(args.duration, 4) + 4,
                                  end_silence_s=args.end_silence)
            set_eyes(session, None)
            if rec['aborted'] or quit_requested():
                quit_game = True
                break
            t_rec = time.time()

            question = u''
            filler = None
            if rec['speech']:
                # filler while we transcribe + think, so there is no dead air
                filler = tts.say(ph['filler'], _async=True)
                if sftp_info:
                    sftp_info[1].get(args.remote_audio_path, args.local_audio_path)
                else:
                    download_audio(ip, args.ssh_port, args.username, args.password,
                                   args.remote_audio_path, args.local_audio_path)
                t_dl = time.time()
                mono = speech_mono_wav(args.local_audio_path, rec['seg'])
                question = transcribe(mono, token, args.lang)
                t_stt = time.time()
                print('timing: listen %.1fs, download %.1fs, stt %.1fs'
                      % (t_rec - t_round, t_dl - t_rec, t_stt - t_dl))
                if is_hallucination(question):
                    print('ignored likely hallucination: %r' % question)
                    question = u''
            else:
                print('no speech detected (peak %d < thresh %d)'
                      % (rec['peak'], rec['thresh']))

            # the STT server returns "" for silence; treat empty or trivially
            # short results as "not heard" so we never feed junk to the LLM
            # (which would answer an imaginary question -> irrelevant reply).
            alnum = [c for c in question if c.isalnum()] if question else []
            if len(alnum) < 2:
                misses += 1
                tts.say(ph['nothing'])
                if misses >= 2:                 # struggling -> give a hint once
                    tts.say(ph['hint'])
                    misses = 0
                rounds -= 1
                continue

            misses = 0
            if quit_requested():
                quit_game = True
                break
            if sftp_info:
                show_thinking(session, sftp_info, ph['thinking_txt'],
                             ph['stop_btn'], ph['exit_btn'])
            set_eyes(session, 0x00A000)         # green while thinking

            t_llm = time.time()
            try:
                answer = ask_llm(question, token, ph['system'])
            except Exception as err:
                print('LLM error: %s' % err)
                set_eyes(session, None)
                tts.say(ph['error'])
                continue
            set_eyes(session, None)
            print('timing: llm %.1fs, total until answer %.1fs'
                  % (time.time() - t_llm, time.time() - t_rec))

            if sftp_info:
                show_on_tablet(session, sftp_info, question, answer,
                               stop_label=ph['stop_btn'], exit_label=ph['exit_btn'])
            if filler is not None:
                try:
                    filler.wait()               # don't talk over the "Hmm."
                except Exception:
                    pass
            tts.say(answer.encode('utf-8'))
            time.sleep(0.3)
        exited_via_menu = quit_game and read_mem_int(memory, EXIT_KEY) > base_exit
        if quit_game and sftp_info and not exited_via_menu:
            # STOP was tapped (not EXIT): leave the tablet on a neutral,
            # button-free screen instead of a frozen page with dead buttons
            show_on_tablet(session, sftp_info, u'', ph['goodbye'],
                           bg='#12203a', show_controls=False)
        try:
            tts.say(ph['goodbye'])
        except Exception:
            pass
        if exited_via_menu and not args.kiosk:
            # EXIT was tapped and nothing else is going to bring the game
            # menu back (we were not launched by the kiosk) -- do it ourselves
            relaunch_kiosk_menu(ip)
    except KeyboardInterrupt:
        print('\nstopping game ...')
        try:
            tts.say(ph['goodbye'])
        except Exception:
            pass
    finally:
        set_eyes(session, None)
        if sftp_info:
            try:
                sftp_info[1].close(); sftp_info[0].close()
            except Exception:
                pass
    print('total questions answered: %d' % rounds)


if __name__ == '__main__':
    main()
