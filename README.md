# AI-OS

AI-OS is a local-first AI agent orchestration platform designed to unify multiple specialized agents behind a single gateway.

Instead of forcing users to choose a single agent for every task, AI-OS routes incoming requests to the most suitable service based on intent, context, and capability. It is built for local execution, modular deployment, and extensibility across autonomous workflows, browser automation, terminal execution, and software engineering tasks.

<p align="center">
  <img src="https://img.shields.io/badge/AI-OS-Local%20Agent%20Platform-blue" alt="AI-OS" />
  <img src="https://img.shields.io/badge/Runtime-Python%203.10%2B-green" alt="Python" />
  <img src="https://img.shields.io/badge/Framework-FastAPI-orange" alt="FastAPI" />
  <img src="https://img.shields.io/badge/LLM-Ollama-purple" alt="Ollama" />
</p>

---

## Overview

AI-OS acts as a control plane for a set of autonomous or semi-autonomous agent services. A user submits a request to the gateway, and the system:

- classifies the intent,
- selects the right agent or service,
- dispatches the task to the relevant runtime,
- collects the result,
- returns a normalized response.

This architecture enables a single interface for heterogeneous operations such as:

- terminal execution,
- code generation,
- browser-based investigation,
- multi-agent coordination,
- autonomous research and planning tasks.

---

## Why AI-OS?

Modern agent systems often become fragmented: every tool has its own interface, model setup, and workflow. AI-OS addresses that by introducing a centralized orchestration layer that makes the multi-agent environment feel like one coherent operating system.

Key design principles include:

- Local-first AI execution
- Service isolation and modularity
- Centralized configuration
- Capable routing based on task type
- Extensible agent registry
- Standardized gateway interfaces

---

## Architecture

```text
                           ┌────────────────────┐
                           │       User         │
                           └─────────┬──────────┘
                                     │
                                     ▼
                           ┌────────────────────┐
                           │   AI-OS Gateway    │
                           │   FastAPI :8000    │
                           └─────────┬──────────┘
                                     │
              ┌──────────────────────┼────────────────────────┐
              │                      │                        │
              ▼                      ▼                        ▼
      ┌──────────────┐      ┌──────────────┐      ┌──────────────┐
      │  Classifier  │      │   Planner    │      │   Registry   │
      └──────┬───────┘      └──────┬───────┘      └──────┬───────┘
             │                      │                        │
             └──────────────────────┼────────────────────────┘
                                    ▼
                              ┌──────────────┐
                              │  Dispatcher  │
                              └──────┬───────┘
                                     │
          ┌──────────────────────────┼──────────────────────────────┐
          │                          │                              │
          ▼                          ▼                              ▼
  ┌──────────────┐          ┌──────────────┐             ┌──────────────┐
  │ Open         │          │ Browser Use  │             │ OpenHands    │
  │ Interpreter  │          │ :8102        │             │ :8103        │
  └──────┬───────┘          └──────┬───────┘             └──────┬───────┘
         │                          │                              │
         └──────────────────────────┼──────────────────────────────┘
                                    ▼
                          ┌────────────────────┐
                          │   Local LLM Layer  │
                          │      Ollama        │
                          │    :11434          │
                          └────────────────────┘
```

---

## Core Workflow

A request flows through the system in the following pattern:

```text
User Request
   ↓
Gateway
   ↓
Intent Classification
   ↓
Task Planning
   ↓
Service Discovery / Registry
   ↓
Dispatcher
   ↓
Target Agent Service
   ↓
Local Model Runtime (Ollama)
   ↓
Result Return
```

This pattern allows AI-OS to act like a centralized orchestration layer without hiding the specialization of each agent.

---

## Included Services

The repository is structured around a central gateway plus multiple specialized service adapters.

| Service | Port | Role |
| --- | ---: | --- |
| Gateway | 8000 | Central request handling, routing, orchestration |
| Open Interpreter | 8101 | Terminal and execution-oriented tasks |
| Browser Use | 8102 | Web browsing and browser automation |
| OpenHands | 8103 | Codebase and software engineering workflows |
| CrewAI | 8104 | Multi-agent collaboration |
| AutoGPT | 8105 | Autonomous planning and research flows |
| Ollama | 11434 | Local LLM inference backend |

---

## Intent Routing

AI-OS classifies requests into general operational categories and routes them to the most relevant service. Examples include:

- `terminal_command` → Open Interpreter
- `code_generation` → OpenHands
- `web_browsing` → Browser Use
- `multi_agent_workflow` → CrewAI
- `autonomous_task` → AutoGPT
- `general_task` → fallback/default handling

This intent-based routing reduces the need for users to manually decide which runtime should process a request.

---

## Project Structure

```text
AI-OS/
├── gateway/                  # Central orchestration layer
│   ├── app/                  # FastAPI app, routers, services, supervisor
│   ├── adapters/             # Agent adapters
│   ├── tests/                # Gateway tests
│   └── README.md
├── services/                 # Specialized agent implementations
│   ├── open-interpreter/
│   ├── browser-use/
│   ├── openhands/
│   ├── crewai/
│   ├── autogpt/
│   └── ...
├── frontend/                 # Frontend interfaces or UI layer
├── docker/                   # Container assets
├── scripts/                  # Utility scripts and validations
├── workspace/                # Local runtime workspaces
├── memory/                   # Persistent memory-related data
├── models/                   # Model assets or metadata
├── docker-compose.yml
├── .env.example
├── README.md
├── todo.md
└── ...
```

---

## Configuration

AI-OS centralizes runtime configuration around environment variables so the same model and service topology can be reused across deployments.

Example configuration:

```env
OLLAMA_BASE_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen3:8b

GATEWAY_PORT=8000
OPENINTERPRETER_PORT=8101
BROWSER_USE_PORT=8102
OPENHANDS_PORT=8103
CREWAI_PORT=8104
AUTOGPT_PORT=8105
```

The system supports service-specific overrides for model selection while still defaulting to a shared base configuration.

---

## Local AI Stack

AI-OS is designed to work with local model inference using Ollama. This keeps the architecture privacy-friendly and allows orchestration to run without depending on external cloud inference for every task.

The repository expects a local Ollama endpoint such as:

```text
http://127.0.0.1:11434
```

---

## Use Cases

AI-OS is designed for scenarios where a single interface must coordinate several specialized AI capabilities:

- developer assistance and code generation,
- browser-assisted research and task execution,
- CLI-focused automation and scripting,
- autonomous workflow orchestration,
- local-first AI agent experimentation.

---

## Roadmap and Future Direction

The project is positioned as a modular AI operating environment with room for expansion in areas such as:

- richer supervisor and planner logic,
- stronger memory persistence across sessions,
- improved service health monitoring,
- more advanced agent specialization,
- better UI and workflow visualization.

---

## License

This project is intended for research, experimentation, and local AI orchestration workflows.

Please review the repository licensing files before production deployment or redistribution.

---

## Contributing

Contributions are welcome. The project is especially suitable for contributors interested in:

- multi-agent orchestration,
- local AI infrastructure,
- service routing,
- FastAPI-based control planes,
- autonomous assistant architecture.

---

## Notes

AI-OS is best understood as an orchestration platform rather than a single-agent application. Its value comes from coordinating multiple specialized agents behind one consistent user-facing interface.

---

# API Contract

All agent services follow a common HTTP contract.

## Health

```http
GET /health
```

Example:

```json
{
  "status": "healthy",
  "service": "open_interpreter"
}
```

## Chat

```http
POST /chat
```

Example request:

```json
{
  "prompt": "Reply with exactly: AI_OS_OK"
}
```

Services return structured JSON responses.

The common interface makes it possible to add or replace agents without redesigning the Gateway.

---

# Gateway API

## Health

```http
GET /health
```

Checks the Gateway itself.

---

## Service Discovery

```http
GET /services
```

Returns the registered services.

---

## Aggregated Service Health

```http
GET /services/health
```

Checks the health of the registered agent services.

This provides a single system-level health view.

---

## Chat

```http
POST /chat
```

Example:

```bash
curl -X POST http://127.0.0.1:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"prompt":"open terminal and run command"}'
```

The Gateway determines the appropriate execution route.

---

# Example End-to-End Flow

A request such as:

```text
build a React application
```

can follow:

```text
POST /chat
      ↓
Gateway :8000
      ↓
Classifier
      ↓
code_generation
      ↓
Planner
      ↓
OpenHands
      ↓
:8103
      ↓
Ollama
      ↓
Local LLM
```

The user interacts with the Gateway rather than directly managing every agent.

---

# Verified Integration

The current implementation has been tested through an end-to-end Gateway pipeline.

The verified path is:

```text
Gateway :8000
      ↓
Classifier
      ↓
Planner
      ↓
Registry
      ↓
Dispatcher
      ↓
Open Interpreter :8101
      ↓
Ollama :11434
```

The reported E2E test result was:

```text
Gateway Service Discovery      PASS
Open Interpreter Health        PASS
Gateway → Open Interpreter     PASS
Open Interpreter → Ollama      PASS
HTTP Status                    200
```

The five-service verification also reported successful health checks and intent routing for:

```text
terminal_command       → open_interpreter
web_browsing            → browser_use
code_generation         → openhands
multi_agent_workflow    → crewai
autonomous_task         → autogpt
```

These results establish that the orchestration and service-routing layer has been integrated successfully in the tested local environment.

---

# Project Structure

The project is organized as a modular multi-service system.

Conceptually:

```text
AI-OS/
│
├── gateway/
│   ├── app/
│   │   ├── services/
│   │   │   ├── classifier.py
│   │   │   ├── client.py
│   │   │   ├── dispatcher.py
│   │   │   └── registry.py
│   │   │
│   │   ├── supervisor/
│   │   │   ├── planner.py
│   │   │   └── supervisor.py
│   │   │
│   │   ├── config.py
│   │   └── ...
│   │
│   └── pyproject.toml
│
├── services/
│   ├── open-interpreter/
│   ├── browser-use/
│   ├── openhands/
│   ├── crewai/
│   └── autogpt/
│
├── scripts/
│   ├── test_e2e_gateway.py
│   └── verify_all_services.py
│
├── workspace/
│   ├── projects/
│   ├── downloads/
│   ├── temp/
│   └── outputs/
│
├── .env.example
├── .gitignore
└── README.md
```

The exact directory structure may evolve as individual agent integrations mature.

---

# Technology Stack

## Core

* Python
* FastAPI
* Uvicorn
* HTTPX
* Pydantic
* `uv`

## AI

* Ollama
* Local LLMs
* LiteLLM where required by individual integrations

## Agent Engines

* Open Interpreter
* Browser Use
* OpenHands
* CrewAI
* AutoGPT

## Architecture

* HTTP microservices
* Service Registry
* Intent Classification
* Task Planning
* Dispatcher
* Local-first execution
* Workspace isolation

---

# Local-First Design

AI-OS is designed to minimize dependency on external AI APIs.

The intended architecture is:

```text
AI-OS
  ↓
Local Agent Services
  ↓
Ollama
  ↓
Local Models
```

This provides:

* Local inference
* Reduced external API dependency
* Better control over data
* Offline-capable components where supported
* Ability to switch models without redesigning the Gateway

Ollama's local API does not require authentication when accessed locally.

---

# Installation

## Requirements

Recommended environment:

* Windows / Linux / macOS
* Python 3.11+
* `uv`
* Ollama
* Git

Some individual agent services may have additional requirements.

---

## Clone

```bash
git clone https://github.com/muzansiddig/AI-OS.git
cd AI-OS
```

---

## Install Ollama

Install Ollama for your operating system and verify:

```bash
ollama --version
```

Then pull the configured model:

```bash
ollama pull qwen3:8b
```

Verify available models:

```bash
ollama list
```

The Ollama API can also be queried directly:

```bash
curl http://127.0.0.1:11434/api/tags
```

---

# Environment Configuration

Create `.env` from `.env.example`.

Example:

```env
OLLAMA_BASE_URL=http://127.0.0.1:11434
OLLAMA_MODEL=qwen3:8b

OPENHANDS_MODEL=${OLLAMA_MODEL}
OPENINTERPRETER_MODEL=${OLLAMA_MODEL}
BROWSER_USE_MODEL=${OLLAMA_MODEL}
CREWAI_MODEL=${OLLAMA_MODEL}
AUTOGPT_MODEL=${OLLAMA_MODEL}
```

Do not commit `.env` if it contains secrets.

---

# Running the System

Start Ollama first:

```bash
ollama serve
```

Then start the individual services.

Example:

```bash
cd services/open-interpreter
uv run python -m app.main
```

Start the Gateway:

```bash
cd gateway
uv run python -m app.main
```

The exact startup commands may differ between agent implementations.

---

# Verify Gateway

```bash
curl http://127.0.0.1:8000/health
```

Then:

```bash
curl http://127.0.0.1:8000/services
```

And:

```bash
curl http://127.0.0.1:8000/services/health
```

---

# Test Chat

```bash
curl -X POST http://127.0.0.1:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"prompt":"Reply with exactly: AI_OS_GATEWAY_OK"}'
```

---

# Testing

AI-OS includes integration-oriented verification scripts.

Gateway E2E:

```bash
uv run python scripts/test_e2e_gateway.py
```

Full service verification:

```bash
uv run python scripts/verify_all_services.py
```

The verification suite checks:

```text
Service availability
       ↓
Health endpoints
       ↓
Gateway discovery
       ↓
Aggregated health
       ↓
Intent classification
       ↓
Planner
       ↓
Service routing
```

---

# Important Current Status

AI-OS currently has a functioning orchestration foundation and verified local integration paths.

However, **passing health checks and E2E routing tests does not mean every agent is production-ready for arbitrary real-world tasks**.

Individual agents may still have limitations related to:

* Browser reliability
* Long-running tasks
* Model quality
* Tool execution
* Context management
* Recovery from failures
* Concurrent requests
* Authentication
* Resource consumption
* Sandboxing
* Permission management

The current milestone should therefore be considered:

```text
Functional Multi-Agent Orchestration Platform
```

rather than:

```text
Fully Production-Hardened Autonomous AI OS
```

---

# Roadmap

## Phase 1 — Core Infrastructure

* [x] Gateway
* [x] Service Registry
* [x] Dispatcher
* [x] Intent Classifier
* [x] Planner
* [x] Central configuration
* [x] Ollama integration
* [x] Standard service contract

---

## Phase 2 — Agent Integration

* [x] Open Interpreter
* [x] Browser Use
* [x] OpenHands
* [x] CrewAI
* [x] AutoGPT
* [x] Health checks
* [x] Service discovery
* [x] Multi-service verification

---

## Phase 3 — Reliability Infrastructure

Planned:

* [ ] Redis
* [ ] Async job queue
* [ ] Background workers
* [ ] Job IDs
* [ ] Job status API
* [ ] Cancellation
* [ ] Retry policies
* [ ] Exponential backoff
* [ ] Dead-letter queue
* [ ] Persistent execution state

---

## Phase 4 — Persistence

Planned:

* [ ] PostgreSQL
* [ ] User sessions
* [ ] Conversation history
* [ ] Task history
* [ ] Agent execution records
* [ ] Artifact metadata
* [ ] Audit events

---

## Phase 5 — Production Reliability

Planned:

* [ ] Authentication
* [ ] Authorization
* [ ] Rate limiting
* [ ] Request IDs
* [ ] Structured logging
* [ ] Metrics
* [ ] Distributed tracing
* [ ] Circuit breakers
* [ ] Service-level timeouts
* [ ] Resource limits
* [ ] Failure recovery

---

## Phase 6 — Agent Intelligence

Planned:

* [ ] LLM-based intent classification
* [ ] Capability-based routing
* [ ] Dynamic planning
* [ ] Multi-agent task decomposition
* [ ] Agent selection based on capabilities
* [ ] Tool selection
* [ ] Result verification
* [ ] Agent fallback
* [ ] Human approval for sensitive operations

---

## Phase 7 — Memory

Planned:

* [ ] Short-term memory
* [ ] Long-term memory
* [ ] Semantic search
* [ ] Vector database
* [ ] Project memory
* [ ] User preferences
* [ ] Task memory

---

## Phase 8 — User Interface

Planned:

* [ ] Web dashboard
* [ ] Task console
* [ ] Agent status
* [ ] Job monitoring
* [ ] Logs
* [ ] Artifacts
* [ ] Workspace browser
* [ ] Configuration management

---

# Long-Running Tasks

The current architecture uses synchronous HTTP execution for the basic execution path.

This is sufficient for:

```text
short requests
health checks
simple commands
basic agent tasks
integration tests
```

It should not be treated as the final architecture for tasks that may take many minutes.

The planned architecture is:

```text
POST /chat
     ↓
Gateway
     ↓
Create Job
     ↓
Redis / Queue
     ↓
Worker
     ↓
Agent
     ↓
Ollama
     ↓
Persist Result
```

The client can then query:

```text
GET /jobs/{job_id}
```

instead of holding an HTTP connection open for the entire task.

---

# Security

AI-OS agents can potentially execute powerful operations.

Especially:

* Open Interpreter
* Browser automation
* Software engineering agents
* Autonomous agents

Therefore the production architecture should introduce:

```text
Authentication
      ↓
Authorization
      ↓
Policy Engine
      ↓
Sandbox
      ↓
Agent
```

Potential controls include:

* Workspace restrictions
* Command allowlists
* Filesystem isolation
* Network restrictions
* Process limits
* Container isolation
* Human approval
* Secrets isolation

The local development configuration should not automatically be exposed to the public internet.

---

# Design Principles

AI-OS follows several architectural principles.

### 1. Local First

Prefer local models and local execution whenever practical.

### 2. Modular Agents

Each agent should be independently replaceable.

### 3. Unified Contract

All services should expose predictable APIs.

### 4. Centralized Configuration

Defaults should be defined once.

### 5. Service Overrides

Individual agents can override defaults when necessary.

### 6. Capability-Based Routing

The Gateway should eventually route based on capabilities rather than fragile keyword rules.

### 7. Fault Isolation

Failure of one agent should not crash the Gateway.

### 8. Observable Execution

Every task should eventually have:

* Request ID
* Job ID
* Agent
* Status
* Logs
* Result
* Artifacts
* Duration

---

# Future Architecture

The long-term architecture is intended to evolve from:

```text
Gateway
   ↓
Keyword Classifier
   ↓
Fixed Agent
```

toward:

```text
                         ┌──────────────┐
                         │    User      │
                         └──────┬───────┘
                                │
                                ▼
                       ┌─────────────────┐
                       │ AI-OS Gateway   │
                       └────────┬────────┘
                                │
                                ▼
                       ┌─────────────────┐
                       │ Intent + Goal   │
                       │ Understanding   │
                       └────────┬────────┘
                                │
                                ▼
                       ┌─────────────────┐
                       │ Task Planner    │
                       └────────┬────────┘
                                │
                                ▼
                       ┌─────────────────┐
                       │ Capability      │
                       │ Registry        │
                       └────────┬────────┘
                                │
                    ┌───────────┼───────────┐
                    │           │           │
                    ▼           ▼           ▼
                Agent A      Agent B     Agent C
                    │           │           │
                    └───────────┼───────────┘
                                │
                                ▼
                       ┌─────────────────┐
                       │ Verification    │
                       │ + Recovery      │
                       └────────┬────────┘
                                │
                                ▼
                       ┌─────────────────┐
                       │ Result +        │
                       │ Artifacts       │
                       └─────────────────┘
```

---

# Why AI-OS?

Existing AI agents are often optimized for a particular capability.

AI-OS attempts to combine them into a single programmable execution layer.

Instead of asking:

> Which agent should I use?

the user asks:

> What do I want the computer to accomplish?

AI-OS determines how the request should be executed.

---

# Project Goals

The long-term goal is to build a local AI operating layer capable of coordinating:

```text
Software Engineering
        +
Browser Automation
        +
Computer Control
        +
Research
        +
Multi-Agent Workflows
        +
Planning
        +
Memory
        +
Verification
```

through one unified interface.

---

# Status

**Current milestone: Multi-Agent Orchestration Foundation**

```text
Gateway                    ✅
Service Registry           ✅
Intent Routing             ✅
Planner                    ✅
Dispatcher                 ✅
Ollama Integration         ✅
Open Interpreter           ✅
Browser Use                ✅
OpenHands                  ✅
CrewAI                     ✅
AutoGPT                    ✅
Health Monitoring          ✅
E2E Routing Verification   ✅
Async Job System           🚧
Persistence                🚧
Authentication             🚧
Sandboxing                 🚧
Observability              🚧
Web Dashboard              🚧
Long-Term Memory           🚧
```

---

# License

Add the project's chosen license here before publishing.

For example:

```text
MIT License
```

if the project is intended to be released under MIT.

---

# Author

**Muzan Siddig**

GitHub:

https://github.com/muzansiddig

Project:

https://github.com/muzansiddig/AI-OS

---

# Disclaimer

AI-OS is an experimental software project.

Agent capabilities depend on the underlying agent framework, model, tools, operating system, permissions, and local hardware.

Do not give autonomous agents unrestricted access to sensitive systems or data without appropriate isolation and authorization.

---

## Documentation

Ollama documentation:

https://docs.ollama.com/

Ollama API:

https://docs.ollama.com/api/introduction

OpenAI-compatible Ollama API:

https://docs.ollama.com/api/openai-compatibility
