# donapt — UX Design Specification

**Version:** 1.2 — 16 December 2026 
**Status:** Approved UX decisions. 
**Scope:** User flow, navigation, form behavior, assessment processing, report interaction, error handling, and final English interface text.

## 1. User journey

### 1.1. Main flow

Welcome page → Medical equipment → Receiving facility → Review information → Assessment processing → Assessment report.

- The user completes one assessment for one medical device and one receiving location.
- The form has two input steps and one review step.
- The user can check and edit the information before starting the assessment.
- The application asks for model clarification during processing only when needed. After clarification, processing continues.
- When the assessment is complete, open the report automatically if there is enough usable information.
- The user can download the report as a PDF or start a new assessment.
- A new assessment opens Medical equipment with an empty form. Do not copy answers from a previous assessment or return to the welcome page.

### 1.2. Current assessment data

- Keep entered information when the user moves between form steps or edits information from the review step.
- Keep form information during the current interaction so the user can return to the review step after a stopped or failed assessment.
- Keep the valid results of completed processing stages after a technical failure so the assessment can be retried.
- Remove temporary processing files and intermediate results when they are no longer needed, or after completion, cancellation, or abandonment.
- Keep the completed report available during the current report interaction for PDF download.
- When the user confirms that they want to leave the assessment, clear its form and report data and stop any active processing.
- Starting a new assessment clears the previous form and report data.
- Do not provide assessment history or recovery of an abandoned assessment.
- Allow only one open assessment per browser session.
- Do not allow another tab to access, modify, replace or abandon the open assessment.
- If the temporary server session expires, clear all assessment information and return to the welcome page when the expiration is detected.

## 2. Navigation

### 2.1. Header

- The welcome page has no header.
- All other screens have the fixed header with the donapt logo as its only navigation element.
- The logo opens the welcome page. If the current assessment would be lost and a confirmation is required, show the correct confirmation modal before leaving.
- If the user cancels the confirmation, stay on the current screen without losing information.

### 2.2. Form progress

Show the progress indicator on the three form screens only.

| Screen | Progress text | Title |
|---|---|---|
| Medical equipment | Step 1 of 3 | Medical equipment |
| Receiving facility | Step 2 of 3 | Receiving facility |
| Review information | Step 3 of 3 | Review information |

- Use three segments for the completed, current, and future steps.
- The indicator shows progress only. The user cannot click the segments to change steps.

### 2.3. Form navigation

| Screen | Back action | Forward action |
|---|---|---|
| Medical equipment | Back to the welcome page. Ask for confirmation if the user has entered information. | Continue to Receiving facility. |
| Receiving facility | Back to Medical equipment. | Continue to Review information. |
| Review information | Back to Receiving facility. | Start assessment. |

- Back keeps the information already entered when moving between form steps.
- Continue validates the current step before moving forward.
- Continue always follows the normal step order, including when editing information from the Review information screen. Keep all previously entered information.
- Scroll to the top when opening a different form step or screen. If validation fails, move to the first invalid field instead.
- Start assessment begins processing directly, without another confirmation.

### 2.4. Leaving an assessment

- Ask for confirmation before leaving an unfinished assessment when entered information would be lost.
- Use the Discard changes confirmation from Section 7.6 for this case.
- Leaving an active assessment through the logo stops processing and clears the current assessment after confirmation. This is different from Cancel assessment, which keeps the form information.
- When the user leaves a completed report, apply the report rules in Section 5.5.
- Use the browser's own leave-page warning for refresh, tab close, or other page exits when data would be lost and the browser supports the warning. Do not try to replace the browser's warning text.
- If the user confirms the browser exit or refresh, the current assessment is abandoned. Clear its data and stop active work. Clean up abandoned processing.
- Browser Back follows the same navigation and confirmation rules as the application when technically possible. Do not block normal browser navigation artificially.

## 3. Assessment form

### 3.1. Form rules

- The Medical equipment step contains one card. The Receiving facility step contains six cards.
- All section content is visible. Independent questions appear in one vertical column.
- Manufacturer and Model, Country and City or region, and Supply voltage and Supply frequency can share a row when there is enough space. On narrow screens, place them one below the other.
- Display longer radio groups vertically on all screen sizes. For Yes / No / I don't know questions, place the answers in one horizontal row when space permits. Allow them to wrap on narrow screens.
- Do not select any answer by default, including I don't know.
- All visible fields are required unless they are optional. I don't know is a valid answer for questions that provide this option.
- Use the label suffix `(optional)` only for optional fields. Do not show required-field asterisks or a general required-fields notice.
- Optional text and number fields may remain empty. Hidden fields are not required. Do not use previously entered values from fields that are currently hidden in the assessment.
- Display the internal value `Unknown` as `I don't know` in the form and review. Keep its meaning in the assessment unchanged.
- Keep important help text visible below the related field. A placeholder is not a replacement for help text.
- Text areas start with four visible lines and can be enlarged vertically. Four lines is the minimum height.
- Limit Manufacturer, Model and City or region to 200 characters each.
- Limit each additional information field to 5,000 characters.
- Do not truncate entered text silently.

### 3.2. Step 1 — Medical equipment

**Manufacturer and Model**

| Field label | Input | Placeholder |
|---|---|---|
| Manufacturer | Required free text | e.g. Mindray |
| Model | Required free text | e.g. DP-50 Expert |

Do not provide manufacturer or model suggestions. Show this help text below Model:

> Enter the exact model, including its variant or version if known.

**Equipment condition**

Show the question:

> What is the current condition of the medical equipment?

Use a required vertical radio group with these options, in this order:

- New
- Used and functional
- Used with faults or non-functional
- Used with unknown functionality
- I don't know

**Additional equipment information**

- Label: `Additional equipment information (optional)`.
- Use a text area with no placeholder.
- Show this help text below the field:

> Include any additional information that may be relevant to the assessment, such as the year of manufacture, equipment label details, available accessories or maintenance history.

### 3.3. Step 2 — Receiving facility

Show the following six cards in this order: Location, Power supply, Environmental control, Water and hygiene, Maintenance and staff, Additional information.

#### Location

| Field label | Input | Placeholder |
|---|---|---|
| Country | Required searchable selector | Select a country |
| City or region | Required text with location suggestions | Search for a city or region |

- List country names in English in alphabetical order. Each country is linked to its ISO country code.
- The user must select a country before entering a city or region. Disable the locality field until a country is selected.
- Search for locations while the user types, using Open-Meteo Geocoding and the selected country. Start the search after at least three characters and wait about 400 ms after the last input before sending the request.
- Show suggestions directly below the locality field, without a separate heading or instruction. Show the place name and the available administrative region and country on the line below it.
- Replace the search icon inside the field with a spinner while searching. Keep the field layout stable. Announce `Searching...` to assistive technology.
- The user selects the correct suggestion. Do not select a location automatically, even if there is only one result.
- Editing the locality text clears its previous geographic selection. Changing the country clears the locality text and its geographic selection. Keep the other facility answers.
- Hide the warning while the user interacts with City or region or its suggestions. When the user leaves them, show the warning from Section 7.3 only if the field has text and no location is confirmed, including when no match is found or the location service fails. If the field is empty, apply only the normal required-field validation.
- The user can continue with the entered country and locality text without geographic data. Do not require another confirmation. An empty locality field is still invalid.
- Never invent coordinates or replace the entered location with another place. Follow the master document when geographic data are unavailable.

#### Power supply

**Question 1**

> How reliable is the electricity supply at the facility?

Use a required vertical radio group:

- Reliable electricity
- Occasional power outages
- Frequent or prolonged power outages
- No electricity
- I don't know

**Question 2**

> What is the main source of electricity?

Use a required vertical radio group:

- Electrical grid
- Generator
- Solar power
- Combination of sources
- Other
- I don't know

**Supply voltage and frequency**

| Field label | Input | Placeholder | Unit |
|---|---|---|---|
| Supply voltage (optional) | Positive number (integer or decimal) | e.g. 230 | V |
| Supply frequency (optional) | Positive number (integer or decimal) | e.g. 50 | Hz |

Both values refer to the main electricity supply. Display the units in the fields. There are no separate voltage or frequency fields for backup power.

**Question 3**

> Does the facility have a backup power supply?

Use Yes / No / I don't know.

If the user selects No electricity in Question 1, hide the main source question, supply voltage, supply frequency, and backup power question. Apply the hidden-field rules in Section 3.1.

#### Environmental control

Show these required questions in order. Each uses Yes / No / I don't know.

- Can the facility control indoor temperature?
- Can the facility control indoor humidity?

#### Water and hygiene

Show these required questions in order. Each uses Yes / No / I don't know.

- Does the facility have reliable access to clean water?
- Can the facility clean and disinfect medical equipment?
- Can the facility sterilize medical equipment?

#### Maintenance and staff

Show these required questions in order. Each uses Yes / No / I don't know.

- Are technical maintenance services available?
- Are staff trained to use this type of medical equipment?

#### Additional information

- Label: `Additional facility information (optional)`.
- Use a text area with no placeholder.
- Show this help text below the field:

> Include any additional information that may be relevant to the assessment, such as available infrastructure, existing equipment or limitations at the facility.

### 3.4. Validation

- Keep Continue enabled. Validate the visible fields of the current step when the user selects Continue.
- If any required field is empty or a number is invalid, stay on the current step and show the error below the affected field.
- Move to and focus the first invalid field or radio group so the user can correct it.
- After an error is shown, update it as the user corrects the answer. Remove the error when the field is valid.
- Use the required-field and numeric error text in Section 7.3.
- An optional number field is valid when empty. When filled, it must contain a number greater than 0 (integer or decimal).
- Location suggestions work during text entry, independently of form validation. The location warning is shown after leaving the field as described in Section 3.3.
- An unconfirmed location is a warning, not a blocking validation error, if the required country and locality text are present.

### 3.5. Step 3 — Review information

- Show two cards: Medical equipment and Receiving facility.
- Each card has one Edit button next to its heading. Use the secondary button style.
- Divide Receiving facility into the same six sections as the form. Keep all sections visible.
- Show the label and value of every field that is visible in the form. Do not show hidden conditional fields.
- Display labels and values as summary rows, using a semantic description list (`dl`, `dt`, `dd`). Keep them on the same row when space permits and stack them on narrow screens.
- Use horizontal separators between rows. Allow long text to wrap without hiding information.
- Show `Not provided` for an empty optional field. Show `I don't know` for an Unknown answer. Do not use these two values as if they mean the same thing.
- Display V and Hz with the supplied numeric values.
- Use the short field labels below, without the `(optional)` suffix or the full form questions.

| Card / Section | Review labels, in order |
|---|---|
| Medical equipment | Manufacturer; Model; Equipment condition; Additional equipment information |
| Location | Country; City or region |
| Power supply | Electricity supply; Main source of electricity; Supply voltage; Supply frequency; Backup power supply |
| Environmental control | Indoor temperature control; Indoor humidity control |
| Water and hygiene | Clean water; Cleaning and disinfection; Sterilization |
| Maintenance and staff | Technical maintenance services; Trained staff |
| Additional information | Additional facility information |

**Edit:** Open the original form step for that card with the existing answers. After Continue and successful validation, follow the normal step order. Keep all previously entered information.

**Back:** Open Receiving facility with the existing answers.

**Start assessment:** Start or resume processing with the reviewed information, following Sections 4.1 and 6.5.

## 4. Assessment processing

### 4.1. Start and loading screen

- Disable Start assessment immediately after the user selects it. While starting, show `Starting assessment...`.
- Prevent repeated clicks or duplicate requests from starting more than one assessment for the same action.
- Open a separate processing screen with the standard header and centered content.
- Show a spinner, the title `Assessment in progress`, the message `Please wait until the assessment is complete. This may take 10–15 minutes.`, and the secondary action `Cancel assessment`.
- Do not show a progress percentage, a countdown, processing stages, search results, provider details, or internal checks.
- Keep the loading indication visible while work is active. Follow the reduced-motion rules in the UI specification.

### 4.2. Cancel an assessment

- Cancel assessment opens the Stop assessment confirmation from Section 7.6.
- If the user selects Cancel in the modal, close it and continue processing.
- If the user selects Stop, stop starting new processing operations. An operation already in progress may finish if it cannot be stopped safely.
- Keep the confirmation modal open while cancellation is in progress. Disable both buttons and show an inline spinner with `Cancelling assessment...` on the Stop button.
- Remove temporary processing files and partial results when safe. Keep the current form information.
- When the previous processing attempt has ended, close the modal and return to Review information automatically.
- If the assessment finishes before cancellation takes effect, close the confirmation modal automatically and display the corresponding result.
- Starting again from Review information begins a new processing run from the beginning. Do not reuse partial results from the stopped run.
- A browser exit or confirmed return to the welcome page abandons the assessment instead of keeping the form for a retry.

### 4.3. Model clarification

When the technical workflow needs the user to confirm the equipment model or version:

- Pause assessment processing until the user answers. This is not a cancellation or failed run.
- Open a separate clarification screen with the standard header and horizontally centered content.
- Show the title and instruction from Section 7.4.
- Display a required vertical radio group with the model or version options supported by sources, followed by `Other model or version` and `I don't know`.
- Do not select any option automatically.
- If the user selects Other model or version, show a required text field labelled `Full model name`, without a placeholder. Show the help text from Section 7.4 below it.
- Continue validates the selected option and the additional field when visible. Show the standard required-field error for missing answers.
- Continue resumes the assessment automatically without another review step.
- If the user provides another model or version, start a new document search for the corrected information.
- If the user selects I don't know, keep the main model. Assess only requirements confirmed as common to the relevant variants. Mark variant-specific requirements Not confirmed. Include a recommendation to check the equipment label when the exact variant remains unknown.
- Limit Full model name to 200 characters.
- If the model or sufficient usable documentation cannot be identified, apply the Unable to assess rules.
- Apply the same abandonment rules as during active processing if the user leaves this screen.

### 4.4. End of processing

- Open the report automatically when a usable assessment is ready. Do not add a separate success screen.
- If some evidence is missing but a usable assessment is possible, show the report with the supported findings and relevant uncertainties.
- If the result is Unable to assess, show its independent failure screen instead of an empty report.
- For a technical error or lost connection, apply Section 6.
- Refreshing or closing the page during processing abandons the current run if the user confirms the browser warning. There is no automatic reconnect or recovery of that run.

## 5. Assessment report

### 5.1. Report structure

Show one scrolling report page. All applicable categories and requirements are visible.

Place the receiving location (city or region and country) below the report title. Do not show the assessment date on the web report.

Display the report sections in this order:

| Section | Content and presentation |
|---|---|
| Equipment overview | A grid with Manufacturer, Model, Equipment type, and Reported condition. Show the short, source-supported equipment description below the grid. |
| Assessment summary | Overall result, a short explanation, important incompatibilities, risks, points to confirm, and the required report notice. |
| Compatibility assessment | A separate card for each applicable technical category, with its individual requirements and results. |
| Recommended actions | A plain list of specific checks or actions before shipping the equipment. |
| Sources | The titles and links of the technical documents supporting the validated report input. |

- Use the visual specifications for cards, technical data blocks, and status badges from `ui-design-spec.md`.
- Display the Equipment overview grid in two columns when space permits and one column on narrow screens. Keep the description below it.
- The Compatibility assessment heading is outside the individual category cards.
- Show Download report in the heading area and New assessment at the end of the report. Show each action only once. The actions are not fixed on screen.

### 5.2. Assessment summary and compatibility findings

Show one of the following overall result labels for a usable report:

- Incompatibilities identified
- Further assessment required
- No incompatibilities identified

Use the overall result and individual statuses produced by the assessment engine. Explain the result in simple English. A positive result is not a safety approval.

Do not show a compatibility score, percentage, status count, or numerical summary. Display the required report notice from Section 7.5 below the overall result and its explanation.

Keep the technical categories in the following order, showing only those that apply:

1. Power supply
2. Environmental conditions
3. Infrastructure and installation
4. Accessories and consumables
5. Maintenance and spare parts
6. Cleaning and reprocessing
7. Staff training
8. Equipment condition and service life

- Keep all requirements of a category inside its own card, separated by horizontal lines. Do not create a separate card for each requirement.
- Within each category, show the requirements in this status order: Incompatible → Potential risk → Not confirmed → Compatible. This order is for presentation only. It is not a score and does not change the assessment logic.
- Place the requirement name and status badge on the same row when space permits. Stack them when there is not enough space.
- Below the name and status, show `Equipment requirements`, followed by `Assessment`, vertically on every screen size.
- Use the approved status labels, icons, and colors. Do not add a status legend.
- Explain important missing or conflicting evidence within the relevant findings and, when needed, in Assessment summary and Recommended actions.
- Keep the required distinction between reported information, geographic estimates, and confirmed technical evidence. Do not present an estimate as a measurement at the facility.

### 5.3. Recommended actions and Sources

**Recommended actions**

- Show the list directly below the section heading, without introductory text.
- Use plain list items. The user does not select, complete, or save individual actions.
- Omit the Recommended actions section, including its heading, when there are no actions.

**Sources**

- Show document titles directly below the section heading, without introductory text.
- Include only technical documents that provided validated information used in the assessment and have a valid source URL.
- If no documents meet these conditions, omit the entire Sources section, including its heading.
- Show each verified document title as a link on its own line. Use the approved document and external-link icons.
- Open document links in a new browser tab, keeping the report open. Use `noopener` for external links.
- Do not display reference numbers, publisher or revision metadata, source page numbers, or individual citations within the public findings.
- Do not list documents that did not support the report input, rejected documents, legal notices, environmental data providers, or internal tools.
- Do not display the historical environmental data period or provider details in the report. The required report notice explains the geographic estimates.

### 5.4. PDF download

- Download report creates a PDF of the current report. PDF is the only download format.
- Use white A4 pages, the donapt logo, the assessment date, and page numbers, following the UI specification.
- Keep the same validated content, section order, findings, statuses, recommendations, source links, and report notice as the web report. Do not run the technical assessment again to create the PDF.
- Do not include navigation or interactive action buttons in the PDF.
- Use the file name `donapt_<manufacturer>_<model>_YYYY-MM-DD.pdf`. Use safe file-name characters for the manufacturer and model values.
- While preparing the PDF, disable Download report and show an inline spinner with `Preparing report...`.
- Enable the button again when preparation ends. The report stays visible and the user can download it again.
- Do not show a success notification after download.
- If PDF generation or download fails, follow Section 6.4.

### 5.5. Leave the report or start again

- If the user selects New assessment before starting a successful PDF download, show the Leave this page confirmation from Section 7.6.
- Apply the same confirmation if the user selects the logo or uses browser navigation to leave the report before download, when technically possible.
- Use the browser's own leave-page warning on refresh or tab close before download, when supported.
- If the user selects Cancel, keep the report and its information.
- If the user confirms Leave, clear the report and form data. New assessment opens an empty Medical equipment step. The logo opens the welcome page.
- After a PDF download has been started successfully, do not show the report download warning. The user can leave or start a new assessment directly.
- Use successful download initiation as the available signal. The browser does not confirm that the user has saved the file on their device. A failed download does not count as a successful download.

## 6. Errors and exceptional states

### 6.1. Unable to assess

When there is not enough usable information to complete a preliminary technical assessment, show a separate failure screen. Do not generate an empty report.

| Element | Text |
|---|---|
| Title | Unable to assess |
| Explanation | There is not enough information to complete a preliminary technical assessment of this medical device. |
| Secondary action | Edit information |
| Primary action | New assessment |

- Edit information opens Review information with the existing form answers.
- New assessment opens Medical equipment with an empty form.
- Do not expose document access, rights checks, internal processing limits, or provider details as reasons for this result.
- Do not use this screen simply because individual requirements cannot be confirmed if a usable report is still possible.

### 6.2. Unexpected error

Show a separate screen when a technical error prevents the assessment from completing.

| Element | Text |
|---|---|
| Title | Something went wrong |
| Explanation | We could not complete your assessment. Please try again. |
| Secondary action | Back to review |
| Primary action | Try again |

- Keep the entered form information and the valid results of completed processing stages.
- Back to review opens Review information with the existing answers.
- Try again resumes processing according to Section 6.5.
- Do not show internal error details or automatically restart the assessment.

### 6.3. Connection lost

If the internet connection is lost during assessment, show a separate screen. It must be available even when the browser is offline.

| Element | Text |
|---|---|
| Title | Connection lost |
| Explanation | Your internet connection was lost during the assessment. Please check your connection and try again. |
| Secondary action | Back to review |
| Primary action | Try again |

- Keep the entered form information and the valid results of completed processing stages. Back to review opens Review information with the existing answers.
- Try again resumes processing according to Section 6.5 when a connection is available.
- If the report has already been completed, open it instead of repeating the assessment.
- Ensure that the previous processing attempt has ended before retrying. Prevent duplicate processing requests.
- Do not reconnect to, resume, or restart the assessment automatically.

### 6.4. PDF generation or download error

- Keep the report visible and keep all its information.
- Show this inline error near the Download report button:

> The report could not be downloaded. Please try again.

- Enable Download report again so the user can retry the PDF download.
- Retrying a PDF download does not restart the assessment.

### 6.5. Retry rules

- After a technical failure or connection loss, keep the valid results of completed processing stages during the current assessment.
- Retry processing from the failed or interrupted stage, reusing valid results from previous stages. Continue with the remaining stages after the retry succeeds.
- If the user returns to Review information without changing the assessment information, Start assessment follows the same retry rules.
- If the assessment information changes, discard previous processing results and start a new assessment run from the beginning.
- After cancellation, abandonment, or loss of the temporary assessment state, do not reuse previous processing results.
- Do not automatically restart the assessment. Individual processing operations may have their own bounded retry rules.
- Prevent duplicate active processing requests.
- An active model clarification is a pause, not a failed run. Continue on that screen resumes processing as defined in Section 4.3.
- If the form has changed and the previous assessment is still active, cancel it and wait until it has stopped before starting a new assessment. Keep Start assessment disabled with `Starting assessment...` while waiting.

## 7. UX writing

### 7.1. Welcome page

Show the logo, title, description, main button, and notice in a single centered layout, in that order. Use the large logo for light backgrounds and show the notice as centered secondary text below the button.

Show `© {year} Aiala Elejalde` in a separate centered footer on the welcome page only. Use the browser's current local year.

| Element | Text |
|---|---|
| Title | Medical equipment donation assessment |
| Description | donapt provides a preliminary technical assessment of the compatibility between a medical device and the conditions of the receiving healthcare facility. |
| Primary button | Start assessment |
| Notice | This assessment does not replace professional inspection or equipment safety checks. |
| Open assessment warning | An assessment is already open in another tab. Please return to that tab. |
| Unsupported browser warning | Please open donapt in an up-to-date web browser. |
| Session opening error | Something went wrong. Please try again. |

Start assessment opens Medical equipment with an empty form. If an assessment is already open in another tab, keep the user on the welcome page and show the warning below the button. Keep the button enabled.

If the browser is not supported, disable Start assessment and display the unsupported browser warning below the button.

If the session cannot be opened due to a technical or connection error, stay on the welcome page, display the error below Start assessment and enable the button again.

Provide instructions in the relevant form step, not in a separate welcome-page guide, tutorial, or FAQ.

### 7.2. Form step instructions

Show the following step title and instruction on each form screen. Use the progress text from Section 2.2 and the field text from Section 3.

| Title | Instruction |
|---|---|
| Medical equipment | Enter information about the medical equipment to be donated. |
| Receiving facility | Provide information about the location and available resources of the receiving healthcare facility. |
| Review information | Check the information you have provided before starting the assessment. |

### 7.3. Form errors and location warning

| Situation | Text |
|---|---|
| Required field or answer missing | This field is required. |
| Invalid voltage or frequency | Enter a number greater than 0. |
| Location cannot be confirmed or location service fails | We could not confirm this location. You can continue, but some conditions may not be assessed. |
| Text exceeds the 200-character limit | Enter no more than 200 characters. |
| Text exceeds the 5,000-character limit | Enter no more than 5,000 characters. |
| Other invalid field value | Please check this answer. |

### 7.4. Model clarification text

| Element | Text |
|---|---|
| Title | Confirm equipment model |
| Instruction | Please select the exact model or version of your equipment. |
| Additional option | Other model or version |
| Unknown option | I don't know |
| Additional field label | Full model name |
| Additional field help | Enter the full model name shown on the equipment label, including its variant or version. |
| Additional field empty | This field is required. |
| Additional field equivalent to any previously entered or selected model | Please enter a more specific model or version, or select “I don't know”. |
| Additional field exceeds the character limit | Enter no more than 200 characters. |
| Primary action | Continue |

### 7.5. Required report notice

Show the following exact text in Assessment summary, below the overall result and its explanation, in both the web report and PDF:

> This is a preliminary technical assessment. It does not replace professional inspection, physical tests, or checks of the equipment's safety and operation. The assessment of temperature, humidity, and altitude is based on geographic data for the selected location. Actual conditions at the healthcare facility may differ.

### 7.6. Confirmation modals

Use the following titles, descriptions, and buttons. The secondary Cancel action is on the left and the primary confirmation action is on the right. Use the modal styles in the UI specification.

| Situation | Title | Description | Secondary action | Primary action |
|---|---|---|---|---|
| Leave an unfinished assessment and lose its information | Discard changes? | Your information will be lost if you leave this assessment. | Cancel | Discard |
| Stop processing and keep the form information | Stop assessment? | The assessment will stop, but your information will be kept. | Cancel | Stop |
| Leave a report before download | Leave this page? | You have not downloaded your report. If you leave this page, the report will no longer be available. | Cancel | Leave |

The confirmation applies to the action that opened the modal. Cancel closes the modal without losing information or changing the active assessment. Use only these two text buttons.

### 7.7. General text rules

- Use simple, direct English at B1 level. Keep instructions and explanations short.
- Use the same labels and terms throughout the form, review, report, and PDF.
- Use the exact text defined in this document for fixed messages. Error screens and loading text are defined in Sections 4, 5, and 6.
- Keep assessment explanations and recommendations specific to the device and the receiving facility.
- Display important uncertainty clearly. Do not claim that a preliminary result confirms equipment safety or that the donation should be accepted.
