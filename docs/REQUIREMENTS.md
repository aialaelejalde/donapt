# donapt requirements

## 1. Product overview

donapt is an AI-assisted web application for the preliminary technical assessment of one commercial medical device and one receiving healthcare facility. It compares documented equipment requirements with reported facility conditions to identify incompatibilities, risks and information to confirm before donation.

## 2. Scope

The application covers a single donation assessment, from the information entered by the user to the final report. It supports the preparation of a donation, not its approval or management.

Included features:

- Equipment and facility information provided by the user.
- Identification of the destination and collection of geographic data, when available.
- Search, legal review and identification of public technical PDF documents.
- Extraction of technical requirements and assessment of their compatibility with the reported conditions.
- An assessment report available on the web and as a downloadable PDF.

Outside the scope:

- Diagnosis, treatment advice, clinical performance assessment and instructions for clinical use.
- Physical inspection, functional tests, safety certification, regulatory approval and final donation decisions.
- Donation logistics, transport, storage, financial assessment, procurement and management of donations.
- User accounts, saved assessment history and permanent document or report storage.

## 3. Functional requirements

The user enters the equipment and facility information, selects the destination location when possible and reviews the form. After submission, donapt searches for technical documents, checks whether they can be used under its legal policy and verifies that they match the requested equipment. It asks for model clarification when needed. It then extracts the technical requirements from the accepted documents, obtains available environmental data, evaluates compatibility and generates a web report that can be downloaded as a PDF.

The backend controls the workflow, applies fixed rules and validates the data. AI models interpret legal provisions, identify equipment and variants, extract technical requirements, evaluate requirements that need context and write the final report. The models return structured data, which the backend checks before using it. Usage limits and budget checks control access to processing and paid services throughout the assessment.

### Assessment form

The form collects the equipment identity, its reported condition and the resources available at the receiving facility. These answers and any additional notes are used later to evaluate the documented technical requirements.

All visible fields are required unless marked as optional.

| Group | Information |
| --- | --- |
| Medical equipment | Manufacturer, exact model (including the variant or version if known), condition and optional additional information. |
| Location | Country and city or region of the receiving facility. |
| Power supply | Electricity reliability, main supply source, optional voltage (V) and frequency (Hz), and backup power availability. |
| Environmental control | Indoor temperature and humidity control. |
| Water and hygiene | Reliable access to clean water, cleaning and disinfection, and sterilization. |
| Maintenance and staff | Technical maintenance services and staff training for this type of equipment. |
| Additional information | Optional information about the facility, its resources and limitations. |

- Equipment condition: new, used and functional, used with faults or non-functional, used with unknown functionality, or unknown.
- Electricity supply: reliable, occasional outages, frequent or prolonged outages, none or unknown. If none, hide the main source, voltage, frequency and backup power. Keep their values for later editing, but exclude them from the assessment.
- Main supply: grid, generator, solar, combination, other or unknown. Voltage and frequency refer to the main supply only and must be positive finite numbers if provided.
- Offer Yes, No and I don't know for capability questions. No answers are selected by default. Missing or unknown is not No.
- Allow notes about manufacture year, label, accessories, maintenance history and other equipment or facility conditions.
- Limit manufacturer, model and locality to 200 characters each and each additional information field to 5,000 characters.
- Allow review and editing before submission. Validate required fields, types, values and location on the backend.
- Use the local assessment start date for the report and its UTC date for climate data.

### Location identification

A geocoding service identifies the destination entered by the user. The confirmed location provides the geographic coordinates and, when available, elevation needed for the environmental assessment.

- Select a country from the country catalogue, which includes all 249 countries and territories worldwide, and search for a locality after entering at least three characters.
- Return valid country-matched suggestions with available administrative areas. Deduplicate records, reject conflicting coordinates and omit conflicting elevation values.
- Return up to 20 location suggestions. Require the user to select a location, even if only one suggestion is available. Link the confirmed location to the current session, country and locality.
- Clear the previous geographic selection when the locality changes; clear both locality and selection when the country changes.
- Warn if the location is unconfirmed, but allow submission with the entered text. Never guess coordinates.

### Document search

A web search service provides results for the requested manufacturer and model. The backend identifies possible technical PDFs and a web source associated with each document. These candidates are passed to legal review and document identification before they can be used for technical extraction. The search itself does not confirm legal permission or equipment identity.

- Search across public websites, not only manufacturer domains. Build each query using the full manufacturer and model and the corresponding document types.
- Use up to four search queries per model, in this order: (1) technical specifications, instructions for use, operator manuals and service manuals; (2) service manuals; (3) technical specifications and datasheets; (4) instructions for use and operator manuals. Limit each query to ten results and five new legal reviews. Stop when three authorized, matching documents are found or all searches are completed. Fewer than three documents may be sufficient for an assessment.
- Identify direct PDF results and PDF links in accessible HTML pages. Prioritize direct results and links related to the model, keeping their original search order within each priority.
- Require an associated source page for each candidate. Prefer a web page that contains a link to the document. Otherwise, use the accessible HTML homepage on the same hostname as the document. The associated page is the starting point for legal review, not proof of permission or authenticity.
- Deduplicate document URLs, exclude social networks and use public HTTPS addresses without bypassing access controls.
- Keep document URLs, source associations and review results for reuse. Distinguish failed searches from completed searches with no usable results.

### Legal review

An AI model interprets the legal provisions that apply to each technical document in two stages: a web review before download and a PDF review before technical use. The backend validates the AI decisions and their supporting evidence, then determines whether the document can be used.

- Apply a commercial-use policy without assuming special permissions or non-commercial exceptions.
- Evaluate six operations independently:
  - Automated access to public web pages.
  - Document download.
  - Temporary storage.
  - Local reading, extraction, indexing and retrieval.
  - AI processing of web text and selected document text for analysis, not for model training.
  - Creation of an original report using technical facts and source references.
- Review the source page and follow relevant links to terms of use, licences and legal notices. Limit the web review to three navigation levels (the initial page is level 1), eight sources in total and three AI generation requests (the AI reviews the available content, requests relevant linked pages when needed or returns its legal decisions). Only allow the AI to request links already identified by the backend. On the last request, it must return the decisions without requesting more pages.
- Download the target PDF only when all six web decisions are allowed. Extract its text locally and select the first and last five pages, pages containing legal terms in the supported languages and nearby pages. Send the selected text and original web evidence to the AI for the final legal review.
- Apply the following policy to each operation:

| Status | Meaning |
| --- | --- |
| ALLOWED | No identified applicable provision prevents the operation, and identified conditions are met. Explicit permission is not required by this policy. |
| RESTRICTED | An applicable prohibition, unmet mandatory condition or unmet express permission requirement prevents the operation. |
| UNCERTAIN | An identified applicable condition cannot be checked with the available information. |

- Apply restrictions only to the operation, document and site they cover, not to unrelated equipment use. A copyright notice, redistribution ban or training-only ban does not automatically prohibit analysis.
- Consider specific permissions and general restrictions together.
- Review relevant linked legal information even if the initial page contains no restrictions. If a legal source is inaccessible, try other relevant sources within the navigation limits. A missing source or a hypothetical restriction alone does not establish UNCERTAIN.
- Require one decision for each of the six operations, with an explanation and supporting evidence when based on a specific provision. Validate the decision structure and exact quotations against the original source text, using source URLs and physical page numbers for the target PDF.
- Authorize only when all six final results are allowed. Exclude restricted, incomplete or invalid decisions; distinguish technical failures from restrictions.
- Delete rejected copies when no longer needed. Do not redistribute manuals. This screening does not provide legal certification.

### Document identification

An AI model checks the identity of each legally authorized document and detects more specific equipment versions. This helps restrict technical extraction to the requested device and determines when model clarification is needed. The backend validates the AI response and documentary evidence.

- Select up to five pages from each end of the document, pages containing the model name and nearby pages. Use shorter model-related text fragments when needed to fit the AI input limit. Accept multi-model manuals only when applicable to the target equipment. If a specific variant is requested, base-model evidence alone is not sufficient.
- Accept supported aliases, abbreviations and minor formatting differences. A partial name, accessory reference or related model is not proof of identity.
- Classify each document as match, mismatch or not confirmed. Validate exact page quotations for match or mismatch. Missing evidence is not mismatch. Extract requirements only from matches.
- Detect all documented versions and manufacturing configurations that provide a more specific identity, even when their technical requirements are similar. Require the complete model name and exact quotations for each variant. Aliases, catalogue numbers, settings, accessories, document revisions and software versions alone are not variants unless the documentation establishes a distinct commercial version or manufacturing configuration.
- Pause processing when the matching documents identify more specific versions and ask the user to confirm the equipment model in the web application. Offer the model names supported by the documents, another full model name and I don't know. Ask again only if later documents identify a more specific version.
- On a confirmed or corrected model, reset search limits and recheck eligible authorized documents before new searches. Reject repeated or equivalent model names entered by the user.
- If the version is unknown, continue with the current model without further clarification. Leave uncertain variant-specific requirements unconfirmed and recommend checking the label.

### Technical requirement extraction

Once document collection ends, the backend prepares the text of the accepted documents. An AI model extracts and combines technical requirements from this text into structured records with documentary evidence. The backend validates the records before compatibility assessment.

- Extract native PDF text locally and use optical character recognition (OCR) when the native text cannot be used. Preserve physical PDF page numbers and original page text.
- Reconstruct technical tables when possible to preserve the relationships between row values, column headers, units and equipment models. Use the full prepared document text when it fits the AI input limit. Otherwise, combine keyword retrieval (search by words) and local semantic retrieval (search by meaning) across all categories, keeping covers and prioritizing essential topics.
- Fall back to reliable page text when table reconstruction fails. If one retrieval method fails, use the available method. Keep the full text of documents without usable retrieval results. If the required content does not fit the input limit, stop extraction rather than silently omit those documents.
- Search systematically for the essential parameters below and other documented requirements relevant to technical compatibility.

| Category | Essential parameters | Other relevant information |
| --- | --- | --- |
| Power supply | External electricity, voltage, frequency, current type | Power ratings, connections, protection, grounding, battery and backup power. |
| Environmental conditions | Operating temperature, relative humidity, altitude | Pressure, condensation and ingress protection. |
| Infrastructure and installation | Specific installation, external water supply | Space, weight, ventilation, mounting, drainage, water quality, gases and connectivity. |
| Accessories and consumables | Required accessories and consumables | Compatible models, components, materials, reagents, replacement and reuse limits. |
| Maintenance and spare parts | Periodic maintenance, specialized technician | Calibration, intervals, spare parts, tools, repair and service restrictions. |
| Cleaning and reprocessing | Cleaning, disinfection, sterilization | Required or prohibited methods, materials and frequencies. |
| Staff training | Specific training | Qualifications and manufacturer-specific training. |
| Equipment condition and service life | Declared service life, pre-use inspection | Usage limits, component lifetimes, safety tests and restrictions on used equipment. |

- Use unknown for essential parameters without sufficient evidence. Omit clearly inapplicable and undocumented non-essential requirements. Essential means extraction priority, not obligation.
- Exclude clinical performance specifications, commercial information, storage, transport and detailed operating or repair procedures.
- Ask the AI to represent each independently assessable requirement with its value, category, subject, obligation, applicability, conditions, alternatives and evidence:
  - Use structured values, ranges or sets for voltage, frequency, temperature, humidity and altitude. Preserve original units, boundaries and tolerances; never turn a nominal value into a limit.
  - Use documented choices or descriptive text for other parameters, retaining values and units. Yes and No require evidence.
  - Distinguish mandatory requirements, recommendations, informative characteristics and undetermined obligations. Unknown values have no obligation or evidence.
  - Distinguish common and model-, component- or configuration-specific requirements. Separate the documentary applicability of a requirement from whether a component is present or used at the facility. Retain applicability conditions separately from maintenance and operating intervals.
  - Keep each permitted alternative complete (e.g. 110 V at 60 Hz or 230 V at 50 Hz), without mixing options.
- Merge equivalent requirements and evidence, and prefer supported values over unknown values for the same scope. When detailed requirements establish an essential parameter, include both the essential parameter and the relevant details. Keep complementary and conflicting specifications separate. Variant differences and valid alternatives are not conflicts.
- Support confirmed requirements with exact quotations, document IDs and physical page numbers. Quote original text, not reconstructed tables.
- Extract supported equipment type, functional description and document titles. Use unknown or descriptive labels if unavailable.
- Validate the AI response in the backend: check the structure, allowed value types, units, relationships, document IDs, page numbers and literal evidence quotations. Retain valid information where possible and record rejected requirements and incomplete options. These checks do not prove that the AI interpreted every specification correctly.

### Environmental data

The backend obtains geographic and historical climate data for the confirmed destination and calculates the temperature and humidity ranges. These estimates are used to compare the local outdoor environment and elevation with the documented equipment operating limits.

- Use elevation from the confirmed geocoding result and a historical climate dataset for hourly outdoor temperature (°C) and relative humidity (%) estimates.
- Use the 60 complete calendar months before the UTC assessment start month. Calculate the minimum and maximum across valid hourly readings, not averages or current weather.
- Validate dates, UTC timestamps, units and readings. Remove duplicates and conflicts; humidity must be 0–100%.
- Retain valid data after partial failures. Record missing values, incomplete hourly coverage, source and period.
- Use estimates only for the confirmed locality, never as actual facility measurements.

### Compatibility assessment

The assessment compares the validated technical requirements with the form answers, notes and environmental data. The backend checks requirements that can be evaluated directly with fixed rules (deterministic evaluation). An AI model evaluates the remaining requirements that need interpretation (contextual evaluation) and checks whether the notes justify changes to direct findings. The backend validates and combines the findings and determines the overall outcome.

- Evaluate reported equipment condition, electricity availability, voltage, frequency, operating temperature, operating humidity and altitude with deterministic rules when possible. Direct comparisons require supported mandatory or recommended requirements, confirmed applicability, and no component-specific subject, conditions, alternatives or conflicts.
- Evaluate electricity availability separately from supply reliability. If external electricity is required and unavailable, assign Incompatible. If it is recommended and unavailable, assign Potential risk. If availability is unknown, assign Not confirmed unless the notes provide sufficient information. If the equipment does not need external electricity, its absence does not affect compatibility.
- Compare main supply voltage directly only when one applicable AC current-type requirement with matching model scope is confirmed and the main supply frequency is reported. Never compare DC requirements with AC mains. Convert compatible units for evaluation and respect tolerances, allowed ranges, discrete values and inclusive or exclusive limits. Use contextual evaluation when documented nominal values or tolerances do not allow a direct numerical comparison.
- Evaluate temperature and humidity separately using the full estimated outdoor range and the reported indoor control:

| Outdoor range | Indoor control: Yes | Indoor control: No or unknown |
| --- | --- | --- |
| Within documented operating limits | Compatible | Not confirmed |
| Outside documented operating limits | Not confirmed | Potential risk |

- Use sufficient reported indoor conditions in contextual evaluation. For altitude, within limits is Compatible; outside mandatory limits is Incompatible and outside recommendations is Potential risk. Missing comparison data is Not confirmed unless alternative information is sufficient.
- Evaluate the equipment condition reported by the user. Assign Compatible if the equipment is new or used and functional, Potential risk if it has faults or is non-functional, and Not confirmed if its condition or functionality is unknown. This evaluation does not confirm equipment safety or compliance with maintenance requirements.
- Apply the same four compatibility statuses in both evaluation methods:

| Status | Meaning |
| --- | --- |
| Compatible | Available evidence supports the criterion. |
| Incompatible | A mandatory, applicable requirement is confirmed as unmet. |
| Potential risk | An adverse condition may affect compatibility, or a recommendation is unmet. |
| Not confirmed | Information is insufficient, uncertain or conflicting. |

- Check applicability first using the confirmed model, intended use and reported configuration, including components and accessories intended for future use. Non-applicable or purely informative requirements have no status; uncertain applicability is Not confirmed. Missing information alone does not make a requirement non-applicable. If a component is confirmed absent and not intended for use, its operation and maintenance requirements do not apply; evaluate the absence of a required component separately.
- Only mandatory requirements can establish incompatibility. If an applicable mandatory requirement has several conditions that must all be met, a confirmed failure of one is sufficient. A documented absence of a requirement does not mean that the resource or practice is prohibited.
- Evaluate each alternative group once. One complete compatible option is sufficient. Incompatible requires all options to fail mandatory criteria; otherwise use Potential risk or Not confirmed as appropriate. An incomplete option cannot establish compatibility.
- Mark applicable documentary conflicts as Not confirmed. Do not choose or combine disputed values.
- Consider notes with structured answers, including reported measurements and component models. Accept a reported component model that matches a documented compatible model unless other information contradicts it; evaluate its condition and availability separately. General water, staff or maintenance availability does not confirm specific requirements. Contradictions between answers and notes remain unconfirmed.
- Give the AI the direct findings as well as the requirements assigned to contextual evaluation. Allow a revision of a direct finding only when additional notes provide relevant evidence that justifies the change. Keep unaffected direct findings.
- Keep individual preventive prohibitions as mandatory warnings without a status when intended practice is unknown and no violation is indicated. Confirmed compliance is Compatible, confirmed violation is Incompatible and a possible violation follows the normal criteria. Requirements for equipment condition, installation, operating conditions, procedures or inspection and alternatives must always follow the normal criteria.
- Require the AI to return findings for the assigned requirements and identify any justified revisions of direct findings. Validate IDs, finding coverage, evidence references, alternative selections and status combinations in the backend. If the AI fails or returns invalid findings, discard invalid results, preserve valid findings and assign Not confirmed to requirements without a valid evaluation. If the review of the additional equipment or facility information is incomplete, preserve the original deterministic findings and record this limitation.
- Determine the overall outcome in this order:

| Outcome | Rule |
| --- | --- |
| Something went wrong | A technical failure prevents a usable assessment or final report. |
| Unable to assess | No usable documented compatibility finding is available. |
| Incompatibilities identified | At least one applicable mandatory requirement is incompatible. |
| Further assessment required | No confirmed incompatibility, but there are potential risks, unconfirmed findings or assessment limitations. |
| No incompatibilities identified | Usable findings are available, with no confirmed incompatibility, potential risk, unconfirmed finding or recorded limitation. |

Generate a report only if at least one usable compatibility finding based on documented technical requirements is available. Reported equipment condition, unknown values and purely informative specifications alone are not sufficient to generate a report. A partial technical failure does not prevent report generation if usable findings remain.

### Assessment report

An AI model writes the report in simple English using the completed compatibility assessment, technical evidence, reported information and environmental data supplied by the backend. The model explains the findings without reassessing compatibility. The backend validates the report and prepares the same content for the web and PDF.

- Generate reports only for Incompatibilities identified, Further assessment required and No incompatibilities identified. Do not generate a report for Unable to assess or Something went wrong.
- Present the same assessment data in the web report and downloadable PDF:
  - Manufacturer, effective model, equipment type, reported condition, brief functional description when supported, location and overall outcome.
  - Assessment summary, compatibility findings grouped by technical category, recommended actions and technical document sources.
  - A fixed notice explaining the preliminary nature of the assessment, the need for professional inspection and the limits of geographic estimates.
- Set the equipment identification, reported condition, location, outcome, finding statuses, category order, source titles, URLs and predefined finding names in the backend. The AI writes the equipment description, assessment summary, finding names when not predefined, equipment requirements, assessment explanations and recommended actions.
- Include each public finding once. Group related findings only with the same category and status, preserving scope and alternatives.
- Require the AI to explain findings using the actual documented requirements, reported or estimated values, units, comparison results and missing information.
- Explain conflicts without publishing disputed values. Keep other confirmed information and recommend verifying the requirement.
- Provide grounded, practical actions for incompatibilities, risks, uncertainties and limitations. Include all mandatory warnings, without assigning them statuses. Do not decide whether to donate.
- List source titles and links separately. Omit internal IDs, quotations, processing details and compatibility scores from report text.
- Omit empty sections and non-applicable findings. Validate report structure, exact finding IDs, grouping, required fields and duplicate actions. Retry report generation once for temporary provider failures or an invalid response, without repeating the technical assessment.
- Allow PDF download and download retries without repeating the assessment.

### Error handling and recovery

The backend keeps the form and intermediate results temporarily while an assessment is active. It controls processing, pauses, failures and retries so completed work can be reused where appropriate. It uses fixed workflow states to manage these actions and inform the user.

- Show processing status and allow cancellation and model clarification.
- Distinguish missing evidence, technical failure, lost connection, cancellation and temporary usage restrictions.
- Allow unchanged retries from the saved failure point, reusing completed work.
- On cancellation, stop new work, wait for operations that cannot safely stop, clear partial results and return to Review with the original form. Restart from the beginning.
- Changed form inputs start a new assessment on submission. Reject conflicting duplicate or outdated actions.
- Keep one active interaction per browser, linked to its tab. Warn other tabs and allow retry when it ends.
- Abandon temporary forms and assessment state when leaving or on expiry. Clear documents and partial results when no longer needed.
- Expire forms and incomplete assessments after 30 minutes of inactivity, and completed reports after 60 minutes of inactivity. Send periodic requests from the web application to the backend to keep open forms and completed reports active. When a model clarification is pending, expire the assessment after 30 minutes without a user response, regardless of these automatic requests.

### Usage and budget control

As donapt is a minimum viable product (MVP), usage limits are necessary to prevent service overload and control operating costs. The backend controls the number of new assessments and the estimated cost of paid AI and web search requests. A persistent database stores daily counts, monthly costs and reserved amounts independently of the temporary assessment state. These checks run before admitting new assessments and before sending paid requests.

Apply the following limits to the public service:

| Limit | Value |
| --- | --- |
| New assessments per visitor per UTC day | 2 |
| New assessments across all visitors per UTC day | 6 |
| Concurrent processing assessments per instance | 2 |
| Shared monthly AI and web search budget | USD 15 per UTC month |
| Initial budget reservation per new assessment | USD 2 |

- Identify visitors with a signed browser cookie, renewed for 30 days when the browser initializes the application. Use a stable signing key across restarts so the same valid cookie continues to identify the visitor.
- Reset counts at midnight UTC and budget on the first day of each UTC month. Count only admitted new Review submissions, never Home or form entry.
- Check daily counts and reserve the initial amount in one atomic database operation. Reject admission if a limit is reached or usage data are unavailable. Duplicate requests must not consume another daily assessment.
- Admitted assessments count even after failure or cancellation. Unchanged retries and clarification answers do not count again; restarting after cancellation or changing inputs does.
- The reservation is neither a charge nor a per-assessment cost limit. Before each paid request, estimate its maximum cost using configured provider rates and, for AI requests, the input token count and allowed output limit. Reserve any additional amount only if the monthly budget permits it.
- Record provider usage before validating response content. Use reported input, cache and output token usage for AI requests and the reported cost for web search requests. Record no cost for unsent requests and the reserved maximum for requests that may have been sent but have an unknown cost. Assign costs to the UTC month in which the request was authorized.
- Release unused budget reservations when an assessment is completed, cancelled, failed or paused. When an existing assessment resumes, reserve only the estimated maximum cost of the next paid request. Each reservation has a five-minute validity period. While processing continues, the backend updates its expiration time every 60 seconds without increasing the reserved amount. If the backend stops unexpectedly, the reservation expires after five minutes without renewal. When the service is running again, release the unused amount and record the maximum reserved cost of any request that may have been sent but has an unknown cost. Do not transfer unused reservations to the next month or record the same cost twice.
- Check on Home whether the visitor's daily assessment limit, the global daily limit and the available monthly budget allow a new assessment. If any limit prevents a new assessment or the usage control service is unavailable, disable Start assessment and display the corresponding warning. Repeat these checks when the user submits the form from Review. Before starting or resuming processing, also check whether the maximum number of concurrent assessments has been reached.
- If a limit, full processing capacity or service restriction blocks submission, keep Review editable for another attempt. On budget interruption during processing, return to Review with the saved workflow and pending operation, not a cancellation or Unable to assess.

## 4. Non-functional requirements

These requirements define how the application must operate to protect user data, manage external services and keep assessments usable and maintainable.

| Area | Requirement |
| --- | --- |
| Usability | Use simple English, clear actions, visible feedback and accessible form controls. Support current web browsers. Keep the agreed navigation, layout and accessibility rules in [UX.md](UX.md) and [UI.md](UI.md). |
| Performance | Bound the size, time and resource use of external requests and document processing. Limit technical PDFs to 64 MiB. Keep status checks and cancellation available during processing; allow only one isolated PDF operation at a time. |
| Security | Use HTTPS, signed secure cookies, session and tab checks, origin checks and protection against unauthorized form submissions. Validate all URLs and redirects to prevent access to private services. Isolate untrusted PDF parsing with restricted permissions and resources. Keep provider credentials and the cookie signing key in the backend only. |
| Privacy | Keep forms, PDFs, results and reports temporary. Send equipment search terms to the web search service, locality and coordinates to geographic data services, and relevant text, answers and assessment data to the AI service with API response storage disabled. Keep persistent usage records limited to counts, receipts, reservations and costs. Keep sensitive data and credentials out of logs and public code. |
| Reliability | Validate external responses, preserve valid partial results where possible, and distinguish technical failures from negative results. Block new paid calls if budget control cannot be confirmed. Clean up temporary resources after use. |
| Maintainability | Keep rules, AI instructions and service integrations separate. Support offline tests with simulated providers and reproducible configuration. |

## 5. Constraints and limitations

The assessment depends on available documentation, user-reported information and external services. Its conclusions are limited to the evidence that can be collected and assessed.

- **Platform and connection:** donapt requires a supported web browser, internet access and available external services. It does not provide offline assessments.
- **Document availability:** only accessible technical PDFs with acceptable legal and identity results can be used. Search and page limits, scanned text, complex tables, missing documentation and conflicting specifications can reduce coverage. A document match does not prove authenticity or completeness.
- **AI:** extraction, interpretation and report wording can contain errors or omissions and vary between runs. External providers apply their own data policies. Structural and evidence checks do not prove the semantic accuracy of every conclusion.
- **Facility information:** the application relies on user-reported details. Geographic estimates describe the selected locality, not indoor measurements or actual facility conditions.
- **Temporary sessions:** restarting or replacing the server can lose the form, progress and report. Download the report before leaving.
- **Usage control:** a cookie identifies a browser, not a person. Clearing it or using another browser can change visitor identity. The monthly budget uses configured provider rates and reported usage.
- **Technical safety:** even No incompatibilities identified does not establish that equipment is safe, functional, legally approved, clinically suitable or ready for donation. Professional checks remain necessary.
