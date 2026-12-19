# Validation

This document summarizes validation of donapt's selected configuration and production deployment.

## 1. Automated tests

Automated tests cover the assessment workflow, web interface, input validation, sessions, API integrations, PDF processing, concurrent assessments, usage control and error handling. External services are simulated and network access is blocked.

Run the tests from the repository root:

```bash
python -m pytest -q -rs
```

**Final Windows regression: 759 passed, 3 skipped, 0 failed.** The three skipped tests require Linux. Optional extraction and MiniLM tests were enabled for this run.

## 2. Assessment workflow

### 2.1. Document search, legal review and identification

| Test | Result |
| --- | --- |
| Document search for 10 equipment models. | The search found at least one PDF that passed the legal review for 9 of the 10 equipment models tested. |
| Legal review of four reference cases. | All four decisions and all 24 individual permission checks matched the expected results. |
| Document identification using 20 reference cases based on five manuals. | All 20 match, mismatch or not confirmed classifications were correct. |
| Model clarification. | Manual model entry, document re-evaluation and continuation with an unknown version worked in live tests. Selection of suggested variants passed offline tests. |

### 2.2. Technical extraction

| Test | Result |
| --- | --- |
| PDF text extraction, OCR and table reconstruction. | Native and scanned text were extracted successfully. When table reconstruction exceeded its time limit, extraction continued using page text. |
| Hybrid retrieval using five manuals and 105 reference evidence checks. | The required evidence was found in 93 of the 105 checks. |
| Extraction using GPT-6.1 Terra on six equipment models. | A total of 452 requirement records passed Python validation, including unknown values. Some tolerances, conditions and requirement groups were interpreted incorrectly. |
| Validation of extracted requirements. | All six extraction responses passed offline replay with the same validated record counts. Tests for invalid structures and evidence passed. |

### 2.3. Environmental data

Tested with Bilbao, Lamu, La Paz and Springfield (Illinois):

- All four locations were confirmed successfully.
- All four locations returned the expected 43,824 hourly temperature readings and 43,824 humidity readings for the five-year period.
- For each location, both calculated ranges matched independent calculations from the same data.
- All four altitude values matched the geocoding results.
- Offline tests for missing data, invalid readings and partial API failures passed.

### 2.4. Compatibility assessment

The AI findings were compared with manually defined reference findings. The acceptance criteria included at least 95% correct statuses, complete coverage, valid responses, no invented facts and no mandatory failure incorrectly marked Compatible.

| Test cases | Correct statuses | Contextual requirements evaluated | Complete responses passing validation |
| --- | ---: | ---: | ---: |
| Six reference cases | 362 of 379 (95.51%) | 379 of 379 | 6 of 6 |
| Five synthetic cases | 29 of 30 (96.67%) | 30 of 30 | 5 of 5 |

- Both sets met the acceptance criteria.
- No invented facts or mandatory failures incorrectly marked Compatible were found. One synthetic case returned Potential risk instead of the expected Incompatible status.

### 2.5. Report generation

Five reports were compared with their input findings:

| Test | Result |
| --- | --- |
| Preserve all compatibility findings. | All 226 findings were retained. |
| Include mandatory warnings. | All seven warnings were retained. |
| Preserve outcomes, conditions and sources. | All five reports passed manual review. |

All five reports were accepted. Minor PDF layout and text-copy issues were observed.

## 3. Complete assessment tests

Live production tests used medical equipment and fictitious facility profiles.

| Equipment | Result |
| --- | --- |
| Gradian UAM Mk 3 | Report generated successfully. |
| Gradian CCV | Report generated successfully. |
| Defibtech DDU-2300 | Report generated successfully. |

Manual browser tests confirmed correct warning messages, preservation of form data, cancellation and repeated submission when processing capacity became available.

## 4. Security and reliability

| Test | Result |
| --- | --- |
| Invalid requests, session access from another tab and duplicate submissions. | All automated checks passed. |
| PDF process isolation. | Linux and Cloud Run checks confirmed separate users, restricted file access and a bounded 128 MiB temporary volume. Linux tests confirmed resource limits and process cleanup. |
| Usage accounting in real Firestore. | Concurrent updates were preserved. A repeated operation after a simulated lost response did not count the assessment twice. Unused reservations were released. |
| Processing capacity. | Two assessments ran at the same time. A third was rejected without consuming a daily assessment. It could start after a processing slot became available, without changing the form. |

## 5. Performance and deployment

Two concurrent assessments were tested with 2 vCPU and 2 GiB RAM. External API responses and usage storage were simulated. PDF processing, retrieval, HTTP requests and report rendering were real.

| Environment | Reports completed | Total time | Peak memory | Additional HTTP requests |
| --- | ---: | ---: | ---: | ---: |
| Linux | 2 of 2 | 199.11 s | 1,610 MiB | 334 of 334 successful |
| Docker | 2 of 2 | 188.87 s | 1,180.28 MiB | 413 of 413 successful |

Both tests passed without running out of memory. These times exclude external API latency.

Cloud Run tests confirmed container startup, the temporary PDF volume, process isolation, public web access and Firebase connectivity. A live Gradian UAM Mk 3 assessment generated a report in about 12 minutes and released its unused budget reservation.

## 6. Limitations

The tests support the use of donapt as a preliminary assessment MVP. They do not establish complete technical or legal accuracy. AI responses can vary, document availability can change, and geographic estimates do not represent actual indoor conditions.

An assessment does not replace professional inspection or confirm equipment safety, clinical performance or regulatory compliance.
