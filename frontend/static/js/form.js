/*
Manages form interactions, field visibility, input
validation, and the review of user answers.
*/

const answers = [["yes", "Yes"], ["no", "No"], ["unknown", "I don't know"]];
const questions = {
    equipment_condition: ["What is the current condition of the medical equipment?", [
        ["new", "New"], ["used_functional", "Used and functional"],
        ["used_with_faults_or_nonfunctional", "Used with faults or non-functional"],
        ["used_unknown_functionality", "Used with unknown functionality"], answers[2],
    ]],
    electricity_supply: ["How reliable is the electricity supply at the facility?", [
        ["reliable", "Reliable electricity"], ["occasional_outages", "Occasional power outages"],
        ["frequent_outages", "Frequent or prolonged power outages"], ["none", "No electricity"], answers[2],
    ]],
    main_source: ["What is the main source of electricity?", [
        ["grid", "Electrical grid"], ["generator", "Generator"], ["solar", "Solar power"],
        ["combination", "Combination of sources"], ["other", "Other"], answers[2],
    ]],
    backup_power: ["Does the facility have a backup power supply?"],
    indoor_temperature_control: ["Can the facility control indoor temperature?"],
    indoor_humidity_control: ["Can the facility control indoor humidity?"],
    clean_water: ["Does the facility have reliable access to clean water?"],
    cleaning_disinfection: ["Can the facility clean and disinfect medical equipment?"],
    sterilization: ["Can the facility sterilize medical equipment?"],
    technical_maintenance: ["Are technical maintenance services available?"],
    trained_staff: ["Are staff trained to use this type of medical equipment?"],
};

const equipment = [["manufacturer", "Manufacturer"], ["model", "Model"],
    ["equipment_condition", "Equipment condition"], ["equipment_notes", "Additional equipment information"]];
const facility = [
    ["Location", [["country", "Country"], ["locality", "City or region"]]],
    ["Power supply", [["electricity_supply", "Electricity supply"], ["main_source", "Main source of electricity"],
        ["voltage", "Supply voltage"], ["frequency", "Supply frequency"], ["backup_power", "Backup power supply"]]],
    ["Environmental control", [["indoor_temperature_control", "Indoor temperature control"],
        ["indoor_humidity_control", "Indoor humidity control"]]],
    ["Water and hygiene", [["clean_water", "Clean water"], ["cleaning_disinfection", "Cleaning and disinfection"],
        ["sterilization", "Sterilization"]]],
    ["Maintenance and staff", [["technical_maintenance", "Technical maintenance services"], ["trained_staff", "Trained staff"]]],
    ["Additional information", [["facility_notes", "Additional facility information"]]],
];
const electrical = ["main_source", "voltage", "frequency", "backup_power"];
const units = {voltage: "V", frequency: "Hz"};

export function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
}

export function icon(name) {
    const inline = document.getElementById("icon-" + name);
    if (inline) return inline.content.cloneNode(true);
    const image = element("img");
    image.src = "/assets/" + name + ".svg";
    image.alt = "";
    return image;
}

export function initializeForm(screen, draft, countryName) {
    for (const placeholder of screen.querySelectorAll("[data-question]")) {
        const name = placeholder.dataset.question;
        const [label, choices = answers] = questions[name];
        const fieldset = element("fieldset", undefined, "field");
        fieldset.dataset.name = name;
        fieldset.append(element("legend", label), radioChoices(name, choices, choices === answers));
        placeholder.replaceWith(fieldset);
    }
    const form = screen.querySelector("form");
    for (const control of form.elements) {
        if (control.type === "radio") control.checked = draft[control.name] === control.value;
        else if (control.name === "country") control.value = countryName;
        else if (control.name) control.value = draft[control.name] ?? "";
    }
    updatePower(form, draft);
    form.addEventListener("input", ({target}) => {
        if (!target.name) return;
        if (target.name !== "country") draft[target.name] = target.value;
        if (target.name === "electricity_supply") updatePower(form, draft);
        const field = target.closest(".field");
        if (field.querySelector(".field-error")) validateField(field, draft);
    });
    return form;
}

export function radioChoices(name, choices, horizontal = false) {
    const group = element("div", undefined, horizontal ? "choices horizontal" : "choices");
    for (const [value, label] of choices) {
        const row = element("label", undefined, "radio");
        const control = element("input");
        control.type = "radio";
        control.name = name;
        control.value = value;
        control.required = true;
        row.append(control, element("span", label));
        group.append(row);
    }
    return group;
}

export function validateForm(form, draft) {
    const invalid = [...form.querySelectorAll(".field")].filter(field => {
        return !field.closest("[hidden]") && !validateField(field, draft);
    });
    invalid[0]?.querySelector("input, textarea")?.focus();
    return !invalid.length;
}

export function showFieldError(field, message) {
    if (!field) return;
    field.querySelector(".field-error")?.remove();
    const controls = [...field.querySelectorAll("input, textarea")];
    const id = (controls[0]?.name || "field") + "-error";
    for (const control of controls) {
        const references = (control.getAttribute("aria-describedby") || "").split(/\s+/).filter(value => value && value !== id);
        if (message) references.push(id);
        if (references.length) control.setAttribute("aria-describedby", references.join(" "));
        else control.removeAttribute("aria-describedby");
        if (message) control.setAttribute("aria-invalid", "true");
        else control.removeAttribute("aria-invalid");
    }
    if (!message) return;
    const error = element("p", undefined, "field-error");
    error.id = id;
    error.setAttribute("aria-live", "polite");
    error.append(icon("circle-alert"), document.createTextNode(message));
    field.append(error);
}

export function fieldMessage(code, limit) {
    if (code === "required") return "This field is required.";
    if (code === "invalid_number") return "Enter a number greater than 0.";
    if (code === "too_long") return "Enter no more than " + (limit === 5000 ? "5,000" : "200") + " characters.";
    if (code === "repeated_model") return "Please enter a more specific model or version, or select “I don't know”.";
    return "Please check this answer.";
}

export function payload(draft) {
    const form = {};
    for (const [key] of [...equipment, ...facility.flatMap(([, fields]) => fields)]) {
        if (draft.electricity_supply === "none" && electrical.includes(key)) continue;
        const value = draft[key] ?? "";
        form[key] = units[key] ? (value.trim() ? numberValue(value) : null) : value;
    }
    return {form, location_ref: draft.location_ref ?? null, utc_offset_minutes: -new Date().getTimezoneOffset()};
}

export function renderReview(screen, draft, countryName) {
    addRows(screen.querySelector("#equipment-review"), equipment, draft, countryName);
    for (const [name, fields] of facility) {
        const section = element("section");
        const list = element("dl");
        section.append(element("h3", name), list);
        addRows(list, fields, draft, countryName);
        screen.querySelector("#facility-review").append(section);
    }
}

export function renderProgress(container) {
    const current = Number(container.dataset.progress);
    const text = element("p", "Step " + current + " of 3", "help");
    const bar = element("div", undefined, "progress");
    bar.setAttribute("aria-hidden", "true");
    for (let step = 1; step <= 3; step++) {
        bar.append(element("span", undefined, step < current ? "done" : step === current ? "current" : ""));
    }
    container.append(text, bar);
}

function updatePower(form, draft) {
    const details = form.querySelector("#electricity-details");
    if (!details) return;
    details.hidden = draft.electricity_supply === "none";
    for (const control of details.querySelectorAll("input")) control.disabled = details.hidden;
    if (details.hidden) for (const field of details.querySelectorAll(".field")) showFieldError(field);
}

function numberValue(value) {
    const text = value.trim().replace(",", ".");
    return /^(?:\d+(?:\.\d*)?|\.\d+)$/.test(text) ? Number(text) : NaN;
}

function validateField(field, draft) {
    const control = field.querySelector("input, textarea");
    if (!control || control.disabled) return true;
    const value = control.type === "radio" ? field.querySelector(":checked")?.value || ""
        : control.name === "country" ? draft.country || "" : control.value;
    const limit = Number(control.dataset.limit);
    let code;
    if (control.required && !value.trim()) code = "required";
    else if (limit && [...value].length > limit) code = "too_long";
    else if (units[control.name] && value.trim()) {
        const number = numberValue(value);
        if (!Number.isFinite(number) || number <= 0) code = "invalid_number";
    }
    showFieldError(field, code && fieldMessage(code, limit));
    return !code;
}

function addRows(list, fields, draft, countryName) {
    for (const [key, label] of fields) {
        if (draft.electricity_supply === "none" && electrical.includes(key)) continue;
        const value = draft[key];
        const choices = questions[key] && (questions[key][1] || answers);
        const shown = key === "country" ? countryName
            : choices ? choices.find(([id]) => id === value)?.[1]
            : units[key] && value?.trim() ? value + " " + units[key] : value;
        const row = element("div", undefined, "summary-row");
        row.append(element("dt", label), element("dd", shown?.trim() ? shown : "Not provided"));
        list.append(row);
    }
}
