# Voice AI Receptionist for Clinics

A real-time voice agent that answers a clinic's phone line and **books, reschedules and cancels appointments in Hindi and English** over live calls, using Claude tool calling into Google Calendar.

**Tech stack:** Python, FastAPI, Twilio (Media Streams), Deepgram (streaming speech-to-text), Claude API, Google Calendar API, Google Cloud Text-to-Speech, WebSockets, Redis

> **Status: prototype.** The figures under *Target results* are the goals this prototype is built to measure. They have not been measured on this code yet; the commands to measure them are in this README.

- Callers speak Hindi, English or a mix of both. Deepgram `nova-3` with `language=multi` transcribes code-switched speech, and each reply sentence is voiced by a Hindi or Indian-English voice depending on its script.
- Claude decides what to do through seven tools: `check_availability`, `book_appointment`, `find_my_appointments`, `reschedule_appointment`, `cancel_appointment`, `transfer_to_staff` and `end_call`. The tools enforce clinic hours, slot length, the booking window and double-booking checks, so the model can't book a slot the clinic doesn't have.
- **Low latency through streaming over WebSockets.** Audio streams in from Twilio, transcripts stream from Deepgram and Claude's reply streams out. The first sentence goes to speech while Claude is still writing the rest. A `batch` mode (wait for the whole reply, then synthesise it) is kept as a baseline so the gain can be measured.
- Barge-in: if the caller talks over the agent, the reply is cancelled and Twilio drops the queued audio.
- Every call's outcome, transcript and per-turn latency go to Redis. `/metrics` and `scripts/report.py` report the task-completion rate and p50/p95 response latency.

## Target results

| Metric | Target |
|---|---|
| Response latency, end of speech → first audio | 2.8 s (batch) → 900 ms (streaming over WebSockets) |
| Pilot | 1 clinic, 340+ calls |
| Task-completion rate | 91% |

> Targets, not measured results: no live calls have been made with this prototype yet. `/metrics` and `scripts/report.py` measure all three from real calls (see [Measuring](#measuring)); replace the table with those numbers.

## How a call works

```
Caller ──PSTN──▶ Twilio ──POST /twilio/voice──▶ FastAPI ──TwiML <Connect><Stream>──▶ Twilio
                   │
                   └──── WebSocket /media-stream (8 kHz mu-law, both directions) ────┐
                                                                                     ▼
                                                                              CallSession
        caller audio ──▶ Deepgram live WS ──▶ final transcript / UtteranceEnd ──▶ Claude (streaming)
                                                                                     │  tool calls
                                                                                     ▼
                                                                          Google Calendar API
        Twilio ◀── mu-law frames ◀── Google TTS (per sentence, hi-IN / en-IN) ◀── sentence chunker
```

One turn in streaming mode, timed from the moment the caller stops talking:

| Field (in Redis `latency`) | When |
|---|---|
| `llm_first_token_ms` | first text from Claude |
| `first_sentence_ms` | first complete sentence ready for speech |
| `first_audio_ms` | **first audio frame sent to Twilio: the response latency** |
| `total_reply_ms` | whole reply sent |

Before calling a tool Claude says a short holding phrase ("एक मिनट, मैं देखती हूँ"), so the caller hears something while the calendar is queried.

### Safety rules in the agent

- Callers can only change or cancel appointments booked from their own phone number. A call with a hidden caller ID can ask questions but can't book.
- No medical advice. For an emergency the agent tells the caller to dial 112 and transfers the call to staff.
- If no staff number is configured, a transfer request gets a callback promise instead of a dead end.
- Refusal fallbacks are on (`LLM_FALLBACKS=default`): if a request is declined by a safety classifier, the API retries it on a fallback model instead of failing the call. Set `LLM_FALLBACKS=off` to send plain requests.

## Project layout

```
app/
  main.py           FastAPI: Twilio webhook, media-stream WebSocket, /metrics, /health
  call_session.py   one live call: Twilio ⇄ Deepgram ⇄ Claude ⇄ TTS, barge-in, timings
  agent.py          streaming Claude agent with tool calling
  tools.py          the seven tools, input validation, caller-ownership checks
  scheduling.py     clinic hours, free slots, bookability rules
  calendar_client.py  Google Calendar backend (+ in-memory backend for tests and chat)
  stt.py            Deepgram live transcription client
  tts.py            Google Cloud TTS → raw 8 kHz mu-law
  sentences.py      splits streamed text into speakable sentences (handles "।")
  store.py          call records, transcripts, latency and the metrics report (Redis)
  prompts.py        system prompt and fixed lines
clinic.json         clinic name, doctor, address, hours, slot length, booking window
scripts/chat.py     talk to the agent by typing (real Claude, in-memory calendar)
scripts/report.py   print task-completion rate and latency from Redis
tests/              call simulation with fake Twilio/Deepgram/Claude/TTS
```

## Running it

### 1. Install

```bash
python -m venv .venv && source .venv/bin/activate
```

```bash
pip install -e ".[dev]"
```

```bash
pytest -q
```

The tests run a full simulated call (Twilio events in, Deepgram transcripts, streamed Claude replies, calendar writes, audio out) with no external services.

### 2. Try the agent by text first

Claude credentials: run `ant auth login` (or set `ANTHROPIC_API_KEY`).

```bash
python -m scripts.chat --show-tools
```

This uses the real Claude agent and tools against an in-memory calendar, so you can check the conversation and tool calls before wiring up phone audio.

### 3. Services for live calls

| Service | What to set up | Settings |
|---|---|---|
| Twilio | A voice-capable number. Under *A call comes in*, set Webhook → `https://<public-url>/twilio/voice` (HTTP POST). | `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `STAFF_PHONE_NUMBER` |
| Deepgram | An API key | `DEEPGRAM_API_KEY` |
| Google Cloud | A service account with a JSON key; enable the **Calendar API** and **Text-to-Speech API**; share the clinic calendar with the service account's email ("Make changes to events") | `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CALENDAR_ID` |
| Redis | Any Redis 6+ | `REDIS_URL` |
| Public URL | e.g. `ngrok http 8000` | `PUBLIC_BASE_URL` |

```bash
cp .env.example .env
```

Fill in `.env`, then start Redis and the server:

```bash
docker compose up redis -d
```

```bash
uvicorn app.main:app --port 8000
```

```bash
ngrok http 8000
```

Or run everything in Docker (put the Google key at `secrets/google.json`):

```bash
docker compose up --build
```

Call the Twilio number. Edit `clinic.json` for your clinic's name, doctor, address, hours and slot length.

## Measuring

Every turn's timings and every call's outcome are stored in Redis.

```bash
python -m scripts.report
```

```bash
curl -s localhost:8000/metrics
```

**Latency, streaming vs batch.** Make a set of test calls with `PIPELINE_MODE=batch`, restart with `PIPELINE_MODE=streaming` and make the same calls again. The report prints p50/p95 of `first_audio_ms` for each mode separately.

**Task-completion rate** = completed ÷ (completed + handed to staff + abandoned), over calls where the caller wanted to book, reschedule or cancel.

- *completed*: a booking, reschedule or cancellation went through
- *handed to staff*: the call was transferred (or a callback promised) before a task completed
- *abandoned*: the caller hung up partway through a task
- Calls that were only questions (timings, address) are counted separately and not in the rate.

## Notes and limits

- Hindi/English code-switching relies on Deepgram's `multi` language mode on `nova-3`. Check it against your callers' speech; `DEEPGRAM_LANGUAGE=hi` or `en-IN` pins a single language.
- The live Twilio, Deepgram and Google integrations need your accounts and were not exercised in CI. CI runs the simulated calls in `tests/`.
- Caller phone numbers are masked in Redis (last 4 digits kept). Transcripts are stored in full; set a retention policy that fits your clinic before real use.
