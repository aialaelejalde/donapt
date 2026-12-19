# donapt architecture

## 1. System overview

donapt is a desktop web application for the preliminary technical assessment of a medical equipment donation. It compares the requirements of one device with the resources and conditions of one healthcare facility. It uses authorized technical documents, information from the user and geographic data to generate an assessment report.

The application uses a single Python backend with separate modules for each assessment stage. The backend serves the web interface, controls the workflow, validates data and communicates with external services. AI is used for tasks that require interpretation; Python controls the process and makes decisions that can be defined by fixed rules.

```mermaid
flowchart TD
    Browser["Web browser<br/>HTML, CSS and JavaScript"]

    subgraph CloudRun["Google Cloud Run"]
        HTTPS["HTTPS endpoint"]

        subgraph Container["Linux container"]
            subgraph Backend["Python backend"]
                Uvicorn["Uvicorn"]
                FastAPI["FastAPI"]
                Sessions["Browser sessions and evaluation lifecycle"]
                Location["Location search and confirmation"]

                subgraph Workflow["Assessment workflow"]
                    Search["Document search"]
                    Legal["Legal review"]
                    Identity["Document identification<br/>and model clarification"]
                    Extraction["Technical requirement extraction"]
                    Environment["Environmental data"]
                    Compatibility["Compatibility assessment"]
                    Report["Report content generation"]

                    Search --> Legal
                    Legal -->|Authorized documents| Identity
                    Identity -->|Collection complete| Extraction
                    Extraction --> Environment
                    Environment --> Compatibility
                    Compatibility --> Report
                end

                Retrieval["Local retrieval<br/>BM25 and MiniLM"]
                Usage["Usage and budget control"]
                PDFReport["PDF report rendering<br/>PyMuPDF"]
                PublicWeb["Public web integration"]
                OpenAIClient["OpenAI integration"]
                ExaClient["Exa integration"]
                MeteoClient["Open-Meteo integration"]

                Uvicorn --> FastAPI
                FastAPI --> Sessions
                FastAPI --> Location
                Location -.->|Confirmed location| Sessions

                Sessions --> Workflow
                Sessions --> Usage

                Search -.-> ExaClient
                Search -.-> PublicWeb
                Legal -.-> PublicWeb

                Legal -.-> OpenAIClient
                Identity -.-> OpenAIClient
                Extraction -.-> OpenAIClient
                Compatibility -.-> OpenAIClient
                Report -.-> OpenAIClient

                Extraction -.-> Retrieval

                Location -.->|Geocoding| MeteoClient
                Environment -.->|Historical climate data| MeteoClient

                OpenAIClient -.->|Cost control| Usage
                ExaClient -.->|Cost control| Usage

                Report -.->|Report data| Sessions
                FastAPI -.->|PDF download| PDFReport
            end

            PDFWorker["Isolated PDF worker<br/>PyMuPDF and Tesseract"]

            Legal -.-> PDFWorker
            Extraction -.-> PDFWorker
        end

        HTTPS <-->|Internal HTTP| Uvicorn
    end

    Exa["Exa API"]
    OpenAI["OpenAI API"]
    Meteo["Open-Meteo<br/>Geocoding and Historical Weather APIs"]
    Websites["Public source websites"]
    Firebase["Firebase<br/>Authentication and Cloud Firestore"]

    Browser <-->|HTTPS| HTTPS
    ExaClient <--> Exa
    OpenAIClient <--> OpenAI
    MeteoClient <--> Meteo
    PublicWeb <--> Websites
    Usage <--> Firebase
```

Solid arrows represent the main execution flow. Dashed arrows represent calls to supporting components. Bidirectional arrows represent request and response communication.

donapt runs in a single Linux container hosted on Google Cloud Run. The backend and PDF worker run under separate Linux user accounts for security. PDF processing is isolated and subject to resource limits to reduce the risk of malicious documents accessing sensitive data, exploiting vulnerabilities or overloading the application. Firebase stores assessment counts and spending records outside the container. All communication with external APIs is handled by the backend, not by the browser.

## 2. Technology stack

The stack keeps the interface simple and performs document preparation and numerical calculations locally. This reduces API costs and gives the backend control over the information sent to AI.

| Component | Technology | Reason |
| --- | --- | --- |
| Frontend | HTML, CSS, vanilla JavaScript | No frontend framework or separate build process. |
| Backend | Python 3.12, FastAPI, Uvicorn | Supports the data processing libraries and HTTP requests during background work. |
| Validation | Pydantic, dataclasses, Decimal | Defined data structures and controlled numerical comparisons. |
| Web access | Requests, Beautiful Soup | Direct HTTP and HTML processing without executing website JavaScript. |
| Search | Exa Lite | Ranked technical document results without buying page content. |
| AI | OpenAI Responses API | Interpretation tasks with structured responses. |
| PDF and OCR | PyMuPDF, Tesseract | Local document processing and report rendering. |
| Retrieval | BM25, Sentence Transformers, MiniLM, PyTorch CPU, LangChain, Qdrant | Hybrid retrieval was selected after comparing keyword and semantic search methods in tests. It provided the best results without paid embeddings or a separate vector database. |
| Geographic data | Open-Meteo Geocoding and Historical Weather APIs (ERA5-Land) | Location, elevation and historical climate estimates. |
| Usage database | Firebase Authentication, Cloud Firestore REST API | Persistent accounting and atomic updates. |
| Deployment | Docker, Linux amd64, Cloud Run, Artifact Registry | One packaged application with managed HTTPS and scaling. |

Shared limits, model names, reasoning settings and API cost rates are defined in `backend/settings.py`.

## 3. Project structure

Each module owns one responsibility. Shared integrations handle external services and local processing.

| Path | Responsibility |
| --- | --- |
| `frontend/templates/` | HTML templates for the application screens. |
| `frontend/static/` | CSS styles and JavaScript for navigation, forms and backend communication. |
| `backend/app.py` | Web application setup and startup and shutdown management. |
| `backend/web/` | API routes, form validation, browser sessions and location references. |
| `backend/workflow/` | Assessment execution, continuation, retries, cancellation and temporary state. |
| `backend/document_search/` | Document search, source identification, download and collection. |
| `backend/legal_review/` | Legal information collection, interpretation and permission decisions. |
| `backend/document_identity/` | Document identity verification and equipment variant detection. |
| `backend/technical_extraction/` | Requirement catalogue, document retrieval, technical extraction and validation. |
| `backend/environmental_data/` | Country catalogue, location selection and climate data processing. |
| `backend/compatibility/` | Direct and contextual evaluation, finding validation and overall outcome. |
| `backend/reporting/` | Report structure, content generation and PDF rendering. |
| `backend/integrations/` | External API clients, secure web access, isolated PDF processing, process control and usage accounting. |
| `backend/assets/` | Images, icons and fonts used by the web application and PDF report. |
| `backend/settings.py` | Shared settings, processing limits, AI configuration and API cost rates. |
| `backend/entrypoint.py` | Production startup and PDF process isolation. |
| `pyproject.toml`, `requirements.txt` | Project dependencies and fixed production dependency versions. |
| `Dockerfile` | Production container build configuration. |
| `.dockerignore` | Files and directories excluded from the Docker build context. |
| `firestore.rules` | Access rules for the usage and budget database. |
| `.env.example` | Template for the environment variables required by the application. |
| `.gitignore` | Files and directories excluded from Git version control. |
| `offline_demo.py` | Local demonstration of the application without external API calls. |
| `README.md` | Project overview and documentation guide. |
| `tests/` | Automated tests. |
| `docs/` | Project documentation. |

AI prompts are stored as text files in the corresponding modules. Each prompt defines the task, its JSON schema defines the response structure, and a Python validator checks the returned data.

## 4. Assessment workflow

`AssessmentWorkflow` in `backend/workflow/run.py` controls the order of the stages. It passes validated data from one stage to the next, stores intermediate results and pauses when user input is required. `EvaluationLifecycle` controls the execution of the workflow independently of the HTTP requests.

### 4.1. Data entry and location

FastAPI serves both the web interface and the backend API from the same domain. JavaScript controls navigation, forms and requests. Python validates the complete submission before starting an assessment.

The backend searches Open-Meteo using standardized country codes and stores the returned locations in the active session. A confirmed location reference connects the form to the selected coordinates and elevation instead of accepting unverified coordinates from the browser.

### 4.2. Document search and legal review

The search module sends manufacturer- and model-specific queries to Exa Lite. Python inspects results and HTML links to identify the PDF and the page that publishes or links to it. Source priority, URL normalization and duplicate detection reduce repeated reviews.

Legal review is divided into two stages because the document itself may contain additional restrictions that are not stated on the source website:

- **Web review:** Python collects the source page, relevant terms, licences and notices. GPT-6 Luna interprets the text and can request more relevant pages through the controlled `read_pages` tool.Python limits navigation and retrieves the requested pages. In the final AI request, GPT must complete the legal review without requesting additional pages.
- **Internal review:** After the web review permits the required operations, Python downloads the PDF and extracts its text. GPT checks internal notices using selected pages and relevant web evidence.

Python validates operation decisions and quotations, and applies the final legal policy. Only documents that pass both reviews proceed to identification. Permission is specific to the document and its source.

### 4.3. Document identification

GPT-6 Luna checks equipment identity and detects more specific versions. Python provides the first and last five pages, pages containing the normalized model name and nearby pages. Smaller model-related fragments are used if the input limit is exceeded.

Python checks the returned quotations against the supplied physical PDF pages, retains matches and pauses the workflow for model clarification when required. Search results and authorized documents can be reused after clarification.

### 4.4. Technical requirement extraction

This stage prepares evidence for GPT-6.1 Terra. Full document content is preferred because isolated passages can omit conditions or related specifications.

- PyMuPDF extracts native PDF text. Tesseract performs optical character recognition (OCR) when native text is absent or sufficiently corrupted. It recognizes English text at a target resolution of 300 dpi, with a limit of 10 million pixels per rendered image.
- PyMuPDF reconstructs tables when possible, preserving the relationships between values, units, headers and models. Original page text remains available for evidence validation.
- Python counts the prepared request through the OpenAI input token count API. If it fits the 50,000-token input budget, no retrieval is needed.
- Otherwise, BM25 ranks pages by keywords and MiniLM ranks them by semantic similarity to queries from the requirement catalogue. MiniLM creates embeddings; Qdrant acts as a local in-memory vector database to store and search these embeddings.
- Reciprocal rank fusion combines the two rankings with equal weights. Python selects pages across documents and topics, prioritizes essential topics and keeps covers and necessary nearby pages. Documents without usable rankings retain their full text. Python checks the input token count again to ensure that the request does not exceed the 50,000-token limit. If the required content does not fit, extraction stops rather than automatically removing information.
- GPT extracts structured requirements and documentary evidence. Python validates the schema, types, units, relationships and quotations against original page text.

The embedding model (`all-MiniLM-L6-v2`) is packaged at a fixed revision to avoid runtime downloads and paid embedding requests. Table reconstruction, BM25 and semantic retrieval have separate time limits and fallback paths.

### 4.5. Environmental data

The environmental module requests hourly outdoor temperature and relative humidity from Open-Meteo's ERA5-Land dataset using the confirmed coordinates. Python validates timestamps, units and readings and calculates minimum and maximum values over the previous 60 complete calendar months.

Elevation, climate values, sources, period and coverage limitations are passed to compatibility assessment as structured data. AI does not retrieve or calculate these values.

### 4.6. Compatibility assessment

The backend separates requirements that can be checked with fixed rules from those requiring interpretation.

- `direct_evaluation.py` compares supported numerical requirements and clear form answers. It normalizes compatible units and respects documented limits and tolerances.
- `contextual_evaluation.py` sends the remaining requirements, evidence, form answers, notes, environmental data and direct findings to GPT-6.1 Terra. The model interprets conditions, applicability and alternatives, and can propose revisions to direct findings when justified by the notes.
- `contextual_validation.py` checks IDs, evidence references, coverage and permitted finding combinations. Invalid contextual results cannot replace valid direct findings.
- Python combines accepted findings, records limitations and determines the overall outcome.

This hybrid design avoids using AI for simple calculations and preserves valid direct results if contextual evaluation fails.

### 4.7. Report generation

GPT-6.1 Terra produces the description, summary, finding descriptions and actions from the validated assessment results. Python fixes equipment and location information, statuses, overall outcome and source URLs.

Python checks the coverage and grouping of finding IDs and builds one report structure for the web view and downloadable PDF. PyMuPDF renders the PDF using local Inter and Plus Jakarta Sans fonts and assets, without a browser-based PDF service or reopening the external PDFs.

### 4.8. AI configuration

Luna is used for legal and identity review to limit cost and response time. Terra handles the more detailed extraction, assessment and report tasks. Extraction uses high reasoning because it combines requirements, conditions and alternatives across documents.

| Task | Model | Reasoning effort | Input limit | Output limit |
| --- | --- | --- | --- | --- |
| Legal review | GPT-6 Luna | Medium | — | 8,000 tokens |
| Document identity | GPT-6 Luna | Medium | 24,000 tokens | 8,000 tokens |
| Technical extraction | GPT-6.1 Terra | High | 50,000 tokens | 48,000 tokens |
| Contextual evaluation | GPT-6.1 Terra | Medium | 32,000 tokens | 16,000 tokens |
| Report generation | GPT-6.1 Terra | Medium | — | 16,000 tokens |

A dash means that the application does not define a separate input token limit for that task. Web legal review allows up to three requests to GPT, including the final legal assessment. All AI requests use the standard service tier, with response storage disabled. Only during web legal review can GPT ask Python to retrieve additional web pages.

## 5. Session and state management

The application does not require user accounts. A signed browser cookie identifies the visitor independently of the temporary session.

- The backend issues a random identifier signed with HMAC-SHA256. A stable key preserves visitor identity across deployments.
- `BrowserSessions` connects the browser cookie, active tab, session ID, confirmed locations and current evaluation. A separate CSRF token protects session requests. Locks prevent simultaneous changes to the same session.
- Starting an assessment creates an evaluation ID and a background thread. The API can return before the evaluation finishes, while the browser periodically requests its progress.
- Workflow state, documents and intermediate results stay in memory or temporary files. Idempotency keys prevent duplicate starts; form snapshots distinguish a retry from a new assessment.
- Periodic browser requests indicate that the interface is still open. The lifecycle removes expired or abandoned assessments and their files.
- Cancellation signals stop the workflow and interrupt supported requests and child processes. A processing slot is not released while cancelled work is still running.

One Uvicorn process keeps temporary state together. Two assessment threads share one PDF processing slot. Bounded child processes handle slow or resource-intensive operations while the parent controls the workflow and spending.

## 6. Usage and budget control

`backend/integrations/usage.py` controls admission and spending independently of the assessment's temporary state. Firestore stores the accounting data so that a service restart does not reset daily limits or the monthly budget. The browser never accesses Firestore directly.

The database uses a dedicated Firebase Authentication identity. The backend obtains an ID token through the REST email/password sign-in API and renews it before expiry. Firestore security rules allow this identity to access only the required collections.

| Collection | Stored data |
| --- | --- |
| `usage_days` | Global assessment count per UTC day. |
| `usage_visitors` | Assessment count per visitor and UTC day. |
| `usage_months` | Spent and reserved amounts per UTC month. |
| `usage_receipts` | Admission identifiers that prevent counting the same start twice. |
| `usage_reservations` | Active funds reserved for an assessment, expiry time and pending paid request. |
| `usage_calls` | Unique completed accounting records for individual paid requests. |

### 6.1. Atomic updates

Two assessments can run simultaneously and share the same global usage and budget limits. The Firestore adapter commits changes together using document version or existence preconditions. A verification operation checks whether documents that were read have changed. If a conflict occurs, the backend reads the data again and retries the operation.

Each assessment admission and paid API request has a unique identifier to prevent duplicate accounting if a database update succeeds but its response is lost. Retrying a database update does not repeat the OpenAI or Exa request. The backend uses conditional REST commits to update Firestore atomically.

### 6.2. API cost accounting

As donapt is a publicly accessible MVP that users can try without creating an account, spending controls are implemented to limit API costs and reduce the financial risk of excessive use.

Amounts are stored as integer microdollars (one millionth of a US dollar) to avoid floating-point rounding errors. The configured rates in `settings.py` calculate the cost of OpenAI tokens and Exa Lite searches.

| Service | Input / 1M tokens | Cached input / 1M | Cache write / 1M | Output / 1M |
| --- | ---: | ---: | ---: | ---: |
| GPT-6 Luna | $0.10 | $0.01 | $0.125 | $0.50 |
| GPT-6.1 Terra | $1.00 | $0.05 | $1.25 | $5.00 |

For input contexts above 272,000 tokens, the cost calculation uses twice the input rates and 1.5 times the output rate. Exa Lite has a configured maximum estimate of $0.004 per search. These are application accounting rates and must be kept aligned with provider pricing.

The spending process is:

1. Reserve $2 from the shared $15 monthly budget when admitting a new assessment. Reserved money is held for possible future requests, not recorded as spent.
2. Before each paid request, calculate its maximum estimated cost. For OpenAI, use the counted input tokens, possible cache writes and the output limit. Reserve more money if needed and reject the request if the budget cannot cover it.
3. After the request, record its reported cost and reduce the reserved amount accordingly. If the request might have been charged but the cost cannot be confirmed, record its reserved maximum. If it was not sent, record zero.
4. Release unused money when work ends or pauses. While an assessment is active, update its reservation expiry every 60 seconds. If the backend stops renewing it for five minutes, a later cleanup can release unused funds and account for any unresolved paid request.

Each authorized request keeps its original month. If accounting fails after receiving a response, the backend can retain that response in memory for continuation.

## 7. Security and data protection

donapt processes public but untrusted documents and accepts requests from a public website. It limits access to temporary user data, validates external inputs and separates PDF processing from processes that contain API credentials.

### 7.1. Web and service access

- Serve the frontend and API from the same HTTPS origin. Check the configured origin, signed cookie, session ownership, tab and CSRF token where required.
- Set the cookie as Secure, HttpOnly and SameSite=Lax with the `__Host-` prefix. Do not store assessment data in the cookie. Use no-store response caching for application data.
- Validate JSON request bodies, required fields, types and size limits. Keep API credentials in the backend environment, never in the frontend or Docker image.
- Restrict Firebase rules to the dedicated backend identity. Use a separate Cloud Run runtime service account without permissions to read application secrets or the usage database through Cloud IAM.

### 7.2. Public document access

`public_web.py` accepts public HTTPS URLs on the default port. It checks DNS addresses before connecting, connects to a validated public IP with normal TLS certificate checks, and repeats validation for redirects. This restricts server-side request forgery (requests to private or internal services through the backend).

Python limits request duration, redirects, content types and downloaded bytes (2 MiB for HTML, 64 MiB for PDFs). It reads HTML without executing scripts and downloads the target PDF without following new redirects after its web permission check. Legal navigation and AI evidence are treated as external input, not trusted application instructions.

### 7.3. PDF process isolation

The container entrypoint prepares isolation before starting the application.

| Process or resource | Configuration |
| --- | --- |
| Backend | Linux UID/GID 12001; private temporary workspace and application environment. |
| PDF supervisor and worker | Linux UID/GID 12002; minimal environment without API credentials. |
| Communication | Private Unix socket with restricted permissions; bounded PDF and JSON messages. |
| PDF temporary storage | Dedicated 128 MiB memory volume at `/pdf-tmp`, accessible only to the PDF user. |

The launcher starts as container root only to set permissions and identities. It prevents privilege escalation and drops privileges before starting Uvicorn. It rejects startup if the required bounded, empty PDF mount is not available.

The supervisor creates a temporary child process for each PDF job. It applies limits on memory address space, CPU time, process count, open files and file size. It also enforces wall-clock timeouts, stops the process tree after failure or cancellation and removes temporary worker files. Only one PDF job runs at a time to control memory consumption.

The backend and PDF worker use separate Linux users but share the same container network and Cloud Run service identity. For security, the runtime service account has no permission to retrieve API credentials. Access to the Cloud Run configuration is also restricted because it contains sensitive environment variables.

## 8. Design decisions and trade-offs

The production architecture prioritizes a small, low-cost MVP over permanent assessment storage and distributed processing.

| Decision | Reason and limitation |
| --- | --- |
| One Cloud Run service, second generation | Supports the Linux startup and PDF isolation design without managing a server. |
| 2 vCPU, 2 GiB RAM, 16 concurrent HTTP requests | Allows two assessment threads, local document retrieval and normal browser requests. The isolated PDF worker remains sequential. |
| Minimum zero, maximum one instance; one Uvicorn worker | Reduces idle infrastructure and avoids normal distribution of sessions across processes. Instance replacement can still interrupt assessments. |
| Instance-based billing | Background evaluations and reservation renewal need CPU after the original HTTP request ends. Cloud Run charges for the time the instance remains active, including periods without user activity before it shuts down automatically. |
| CPU-only Docker image with fixed Python dependencies and preloaded MiniLM | Avoids GPU cost, runtime installations and model downloads. Python dependencies and the model are pinned; system packages may change when rebuilt. The image is larger than a simple web backend. |
| Firestore in a separate Firebase project | Keeps usage limits independent of hosting and temporary state. Firebase uses Spark, separate from the billable hosting project. No permanent form or report database is needed. |
| No visitor login or external abuse-control service | Keeps access simple for an MVP. The signed cookie is not a permanent personal identity, and automated visitors can still consume shared availability. |
| Bounded search, retrieval and API calls | Limits resource use and cost, but available documentation or selected content may not cover every technical requirement. |

Cloud Run and Firestore use the European region `europe-west1`. The hosting service and the usage database are deployed in separate projects. Configuration, release management and infrastructure budgets are described in [Deployment](DEPLOYMENT.md).

Temporary sessions and reports cannot be restored after an instance restart. Firestore preserves counts and spending only. The result is a preliminary technical assessment, not confirmation of equipment safety or clinical suitability.

See [Requirements](REQUIREMENTS.md) for functional rules and limits, [API](API.md) for HTTP contracts, and [Validation](VALIDATION.md) for verification of the technical decisions.
