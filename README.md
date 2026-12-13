# Waypoint

**You plan the trip. Waypoint protects the journey.**

Waypoint is an autonomous travel-disruption concierge. It watches a traveller's bookings, and when a flight, train or bus is cancelled or delayed, or a hotel is overbooked, it finds a replacement, checks it against the traveller's own price limit, pays for it with their saved PayPal, and explains what it did.

---

## Table of contents

1. [The problem](#the-problem)
2. [The idea](#the-idea)
3. [How it works](#how-it-works)
4. [Features](#features)
5. [Tech stack](#tech-stack)
6. [Project structure](#project-structure)
7. [Getting started](#getting-started)
8. [Configuration](#configuration)
9. [Running the tests](#running-the-tests)
10. [Demo walkthrough](#demo-walkthrough)
11. [Deploying to Render](#deploying-to-render)
12. [Security](#security)
13. [Known limits](#known-limits)
14. [Roadmap](#roadmap)
15. [Team](#team)

---

## The problem

Plans break and deadlines do not move. A train is cancelled the day before a competition, a connection is missed, a hotel has no room. The traveller then spends three to four hours comparing options under stress, and often pays whatever is shown first.

## The idea

Give a travel agent three things that make it safe to act alone:

1. **A limit set by the traveller.** Budget comfort of low, medium or high.
2. **PayPal consent given once**, on PayPal's own page, so the agent can pay inside that limit without a popup.
3. **A human approval step** for anything above the limit.

**Design principle: AI suggests, rules spend.** AI helps with options, planning and explanations. Money decisions are made by plain, tested Python rules. The AI never moves money.

## How it works

One disruption goes through six steps:

```mermaid
flowchart LR
    A[1. Detect] --> B[2. Find options]
    B --> C[3. Check guardrail]
    C --> D{4. Decide}
    D -->|Inside ceiling and auto-rebook on| E[5. Pay with saved PayPal]
    D -->|Above ceiling| F[Wait in Alerts for approval]
    D -->|No option fits or no PayPal| G[Fallback options or clear block]
    F -->|Approved| E
    E --> H[6. Tell the traveller]
    G --> H
```

1. **Detect.** An event arrives on the live feed: flight cancelled, cancelled plus a 30-hour delay, missed connection, or hotel overbooked. The demo controls publish these on purpose.
2. **Find options.** Waypoint builds alternatives: same route, another mode (for example train instead of flight), a nearby departure, or a hotel close to where the traveller usually stays.
3. **Check the guardrail.** Each option is tested against a ceiling: the original price times a multiplier, plus any saving left in the trip pool.
4. **Decide.** The outcome depends on the check (table below).
5. **Pay.** The replacement is charged to the saved PayPal. The old booking is refunded or voided.
6. **Tell the traveller.** An alert goes out by push, SMS or email with the reasoning, and the decision stays visible in the app.

### The guardrail

| Budget comfort | Ceiling multiplier |
|---|---|
| Low | 1.3 × original price |
| Medium | 1.6 × original price |
| High | 2.0 × original price |
| Pay-after items (such as hotels) | 2.5 × original price |

**Trip pool.** When a rebooking costs less than its ceiling, the saving is added to the trip pool and can raise the limit for a later disruption on the same trip.

### Decisions

| Situation | What Waypoint does | Who decides |
|---|---|---|
| Best option is inside the ceiling and auto-rebook is on | Rebooks and charges the saved PayPal, then notifies | The rules |
| Best option is above the ceiling | Stops and waits in Alerts with the options | The traveller approves or declines |
| No option fits, or PayPal is not saved | Shows fallback options, or blocks with a clear message | The traveller |

## Features

### Disruption handling
- Autonomous rebooking within the limit, with the reasoning shown for every decision.
- **Alerts:** approval screen for anything above the ceiling. Approve, decline, or choose another option.
- **Explore:** every alternative for a booking with a green or red guardrail verdict, and manual switching (a warning appears if the choice crosses the limit).
- **Compare view:** the original booking next to its replacement, line by line.
- **Past stays:** Waypoint learns where the traveller likes to stay and picks hotels near that area, only if the traveller allows it.

### Payments (PayPal sandbox)
- **Save PayPal once with the Vault.** The traveller approves on PayPal's page and Waypoint stores only a token.
- **Automatic charge with no popup** inside the limit. Authorize and capture for approval flows.
- **Cancel** a booking or a whole trip and see the refund. The PayPal payment is refunded or voided.
- **Transactions page:** every payment in a sortable AG Grid table.

### Live travel data
- Live train schedules, timings, running days and delays from **RailRadar**, merged across nearby stations.
- Live train running status by train number (for example `12919`), cross-checked against IRCTC and Where Is My Train on sample trains.
- Live flight options with durations, stops and prices from **HasData**.
- Train fares and seat availability are **never invented**. The chat points the traveller to IRCTC to verify them.
- Results are cached for 90 seconds, with HTTP timeouts and retries.

### AI chat concierge
- **Gemini** (`gemini-3.5-flash-lite`), with an LLM router that classifies each message and extracts the route and date.
- Understands **Hinglish and typos**. Example: `mujhe kal train se delhi se lucknow jana hai` is read as a train from Delhi to Lucknow tomorrow.
- Resolves relative dates ("kal", "parso", "tomorrow", "friday") using the current Asia/Kolkata date.
- Resolves regions and states to station groups ("Punjab" gives LDH, ASR, JUC, BTI) and looks up unlisted towns live. 100+ stations are covered.
- Replies **stream token by token** (`POST /api/chat/stream`). Greetings, account questions and 5-digit train numbers answer instantly without an LLM call.
- Chat history survives tab switches and refreshes, with a Clear chat button.
- Falls back to keyword rules when no Gemini key is set.
- **Travel-planning agent** (LangGraph with Gemini, built by Muskan) with a human approval step. It uses Postgres when available and an in-memory saver otherwise.

### Booking
- **Start a journey:** pick stations, date and budget, see options by class (1A, 2A, 3A, SL, CC) with green or red budget verdicts and labels (Best value, Fastest, Most comfortable), and book. The fare becomes the booking's baseline, so the same disruption protection applies.
- **New trip:** enter a trip already booked so Waypoint can protect it.

### Account and interface
- **Profile:** budget comfort, alert channel, permissions (auto-rebook, learn from history), contact card, avatar.
- Email OTP sign-in to verify a new account.
- Live feed in the browser through a WebSocket. Demo controls fire a disruption on a specific booking.

## Tech stack

| Layer | Technology | Role |
|---|---|---|
| Backend | Python 3.14, FastAPI, Uvicorn, Pydantic | REST API, validation, WebSocket live feed, SSE chat streaming |
| Database | SQLAlchemy on SQLite | Members, trips, bookings, decisions, payments, saved PayPal tokens (SQL Server via pyodbc is possible) |
| Event feed | Local event bus, optional Azure Event Hubs adapter | Delivers each disruption to the agent. The demo runs on the local bus |
| Decision engine | Plain Python guardrail | Ceiling, trip pool, approval rules. **No LLM involved** |
| Payments | PayPal REST API (sandbox): Orders v2, Refunds, Vault v3 | Authorize and capture, refund or void, save PayPal with consent, charge the saved account |
| Payment safety | `PayPal-Request-Id`, server-side amounts, rollback on failure | No double charge, no browser-chosen price, no half-created booking |
| Live train data | RailRadar API | Schedules, timings, running days, live status and delays, station search |
| Live flight data | HasData API | Flight options, durations, stops, prices |
| Data access | httpx, in-memory cache | 90-second cache, timeouts and retries |
| AI (router) | Gemini `gemini-3.5-flash-lite`, structured output | Classifies intent, extracts route and date, handles Hinglish and typos |
| AI (chat) | Gemini, keyword rules as fallback | Answers questions about trips, budget, limits and live travel data |
| AI (planning) | LangGraph, LangChain, Gemini, Postgres checkpointer (in-memory fallback) | Trip-planning flow with a human approval step |
| Frontend | React 18, Vite, AG Grid | Home, Explore, Profile, Chat, Start a journey, Transactions |
| Tests | pytest | Payment, booking, router and live-provider checks, all offline |

PayPal amounts use a fixed demo rate of ₹85 to $1, and the code refuses to run against live PayPal.

## Project structure

```
waypoint/
├── backend/
│   ├── app/
│   │   ├── main.py              # FastAPI app, routes, WebSocket
│   │   ├── agent.py             # Disruption agent: decide, approve, choose
│   │   ├── explore.py           # Explore, switch, bookings payloads
│   │   ├── chat.py              # Chat concierge
│   │   ├── chat_agent.py        # ADK chat agent
│   │   ├── router.py            # LLM router (intent, route, date)
│   │   ├── live_providers.py    # RailRadar and HasData clients
│   │   ├── journey.py           # Start a journey
│   │   └── config.py            # Environment configuration
│   ├── tests/                   # pytest suite
│   ├── travel_agent_langgraph_complete/   # LangGraph planning agent
│   ├── requirements.txt
│   └── .env.example
├── frontend/
│   ├── src/
│   │   ├── components/          # Chat, Profile, StartJourney, ...
│   │   ├── api.js               # REST helper
│   │   └── live.js              # WebSocket live feed
│   └── vite.config.js           # Dev proxy to the backend
├── azure/                       # Optional Azure adapters and notes
└── tableau/
```

## Getting started

### Prerequisites

- Python 3.14 (earlier 3.x versions may also work)
- Node.js 18 or newer
- A PayPal **sandbox** app (client ID and secret)
- API keys for RailRadar, HasData and Gemini (see [Configuration](#configuration))

### 1. Clone

```bash
git clone https://github.com/shub1504/waypoint-.git
cd waypoint-
```

### 2. Backend

### 1. Python Virtual Environment & Backend

Use `.venv` (or `venv`) — both are already ignored in `.gitignore`. Creating it inside `backend/.venv` (or at the repo root `.venv`) works well:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload          # http://localhost:8000/api/health

cd ../frontend                          # second terminal
npm install
npm run dev                             # http://localhost:5173
```

Click the scenario buttons. You should see `bus: local  db: sqlite` in the header.
Run the tests any time: `cd backend && python -m pytest -q`

## Then switch on Azure

Follow `azure/README.md`, then `tableau/TABLEAU_GUIDE.md`. Nothing in the code changes; the
`.env` file decides whether it uses the local queue/SQLite or Event Hubs/Azure SQL.

## Demo order that tells the story

1. **Flight cancelled → auto-rebooked**: ₹4,200 original, rebooked at ₹4,900 under a ₹6,720 limit.
2. **Every option above the ceiling**: Rohan (low budget). Agent refuses to auto-book, asks him.
3. **Long delay → budget pool**: a freed hotel night lets the flight go above the normal ceiling.
4. **Hotel overbooked**: picks the stay near the temple, not the cheapest one 4.5 km away.
5. **Train sold out**: offers a bus or a nearby station, including the extra cab cost.
6. Show Tableau: stay preferences cluster, decisions by outcome, trip budgets.

Press **Reset demo data** between runs.

## What is mocked

Flight, train and hotel inventory is a mock dataset (`backend/app/inventory.py`), since free real
flight APIs were not usable. `search_transport` and `search_hotels` are the only two functions to
replace when you get a real supplier API.
=======

