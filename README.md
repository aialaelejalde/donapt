<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/donapt-logo-light.png">
    <source media="(prefers-color-scheme: light)" srcset="docs/images/donapt-logo-dark.png">
    <img src="docs/images/donapt-logo-dark.png" alt="donapt logo" width="450">
  </picture>
</p>

# donapt

[![Tests](https://github.com/aialaelejalde/donapt/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/aialaelejalde/donapt/actions/workflows/tests.yml)

donapt is a web application that provides a preliminary technical assessment of medical equipment donations. It compares the technical requirements of a specific medical device with the resources and conditions of the receiving healthcare facility. It combines AI, rule-based evaluation and geographic data to generate an assessment report.

**Try the application:** [https://donapt.cloud.run/](https://donapt.cloud.run/)

## Motivation

Medical equipment donations can improve access to healthcare in facilities with limited resources. However, equipment is sometimes donated without checking whether the receiving facility has the resources needed to use and maintain it.

According to the [World Health Organization (WHO)](https://www.who.int/publications/i/item/9789240093621), donations should consider the needs, infrastructure and resources of the receiving facility.

Without a preliminary technical assessment, donated equipment may remain unused, create safety risks or generate additional costs instead of providing benefits.

Not all organizations involved in medical equipment donations have access to biomedical engineers. Even when these professionals are available, an initial assessment can help them identify technical barriers early and determine whether a donation is worth pursuing before investing further time and resources.

donapt was created to support this process. It helps donating hospitals, NGOs, intermediary organizations and receiving healthcare facilities identify incompatibilities, potential risks and requirements that need further verification before sending or accepting medical equipment.

## Features

- Enter information about the medical equipment and the resources available at the receiving facility.
- Automatically search for technical documents, review their conditions of use and check that they match the requested equipment model.
- Ask the user to confirm the equipment version when more specific models are identified.
- Extract technical requirements and supporting evidence from PDFs, including scanned text and technical tables.
- Obtain elevation and estimated outdoor temperature and humidity ranges for the selected location using five years of historical climate data.
- Compare documented requirements with facility conditions using fixed Python rules and AI for requirements that need interpretation.
- Identify compatible requirements, incompatibilities, potential risks and unconfirmed requirements.
- Generate a report with an overall assessment, findings by technical category, recommended actions and source references. View it online or download it as a PDF.

## How it works

```mermaid
flowchart TD
    Form["Equipment and facility information"] --> Collection["Document search, legal review and identification"]
    Collection -->|Model clarification needed| Clarification["User selects a model or continues with the current model"]
    Clarification --> Collection
    Collection -->|Matching documents available| Extraction["Technical requirement extraction"]
    Extraction --> Environment["Environmental data"]
    Environment --> Compatibility["Rule-based and AI compatibility assessment"]
    Compatibility --> Report["Web and PDF assessment report"]
```

Python controls the workflow, validates AI responses and performs direct comparisons when possible. The AI checks document content, extracts requirements, evaluates conditions that need interpretation and writes the report text.

## Screenshots

### Home

<p align="center">
  <img src="docs/images/home.png" alt="donapt home page" width="49%">
</p>

### Assessment form

<p align="center">
  <img src="docs/images/medical-equipment.png" alt="Medical equipment information" width="49%">
  <img src="docs/images/receiving-facility.png" alt="Receiving facility information" width="49%">
</p>

### Review and processing

<p align="center">
  <img src="docs/images/review-information.png" alt="Review assessment information" width="49%">
  <img src="docs/images/assessment-in-progress.png" alt="Assessment in progress" width="49%">
</p>

### Assessment report

<p align="center">
  <img src="docs/images/assessment-report.png" alt="Web assessment report" width="49%">
  <img src="docs/images/assessment-pdf.png" alt="Downloadable PDF assessment report" width="49%">
</p>

The screenshots show an example assessment of the Gradian UAM Mk 3 for a sample facility in Accra, Ghana.

## Technology stack

| Component | Technology |
| --- | --- |
| Frontend | HTML, CSS, JavaScript |
| Backend | Python 3.12, FastAPI, Uvicorn |
| AI | OpenAI GPT-6 Luna and GPT-6.1 Terra |
| Web search | Exa Lite |
| PDF processing and OCR | PyMuPDF, Tesseract |
| Hybrid document retrieval | BM25, Sentence Transformers (MiniLM), PyTorch CPU, LangChain, Qdrant |
| Geographic and climate data | Open-Meteo Geocoding and Historical Weather APIs (ERA5-Land) |
| Usage and cost control | Firebase (Authentication and Cloud Firestore) |
| Deployment | Docker, Google Cloud Run, Artifact Registry |
| Testing | pytest |

Document processing and retrieval run locally within the backend container. Downloaded PDFs are processed by an isolated worker for security. Assessment data is temporary; the database stores usage and spending records, not assessment reports.

## Project structure

```text
donapt/
├── backend/              # Python backend and assessment workflow
├── frontend/             # Web interface
├── tests/                # Automated tests
├── docs/                 # Documentation and screenshots
├── .dockerignore         # Files excluded from the Docker build
├── .env.example          # Environment variable template
├── .gitignore            # Files excluded from version control
├── Dockerfile            # Production container build
├── firestore.rules       # Usage and cost database access rules
├── offline_demo.py       # Local demo with simulated external services
├── pyproject.toml        # Python project configuration
├── requirements.txt      # Production dependencies
├── LICENSE               # Project license
└── README.md             # Project overview
```

## Getting started

Open [donapt](https://donapt.cloud.run/) in a desktop browser to start an assessment. No account is required.

The current version is a minimum viable product (MVP). To control operating costs, the public application allows two assessments per visitor and six assessments across all visitors per day, subject to a shared API spending limit.

To run or deploy your own instance, follow the [deployment guide](docs/DEPLOYMENT.md), which explains the required services, environment variables, Docker build and Cloud Run configuration.

## Testing and validation

- 762 automated tests passed.
- Document search, legal review, equipment identification, technical extraction, environmental data, compatibility assessment and report generation were tested separately.
- More than 95% of the compatibility statuses assigned by AI matched the expected results.
- Complete assessments successfully generated reports for three equipment models using the deployed application.
- Performance tests confirmed that donapt can run two assessments at the same time with 2 vCPU and 2 GiB of RAM, without exceeding the memory limit.
- Tests for session handling, usage accounting, processing limits and PDF process isolation all passed.

See the [validation report](docs/VALIDATION.md) for the results and limitations of these tests.

## Documentation

- [Requirements](docs/REQUIREMENTS.md)
- [Architecture](docs/ARCHITECTURE.md)
- [API](docs/API.md)
- [Deployment](docs/DEPLOYMENT.md)
- [Validation](docs/VALIDATION.md)
- [UX](docs/UX.md)
- [UI](docs/UI.md)

## License

Copyright (c) 2026 Aiala Elejalde.

This project is licensed under the GNU Affero General Public License v3.0 (AGPL-3.0-only). See [LICENSE](LICENSE) for details.

## Disclaimer

donapt provides a preliminary technical assessment, not a final donation decision. Results depend on available documents, user information, geographic estimates and AI interpretation. This assessment does not replace professional inspection, physical tests or checks of equipment safety and operation. Actual environmental conditions at the healthcare facility may differ from the estimated values.
