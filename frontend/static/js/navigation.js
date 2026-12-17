/*
Manages navigation between screens and confirmation
dialogs when leaving the assessment process.
*/

import {createAssessment, renderReport} from "./assessment.js";
import {element, fieldMessage, icon, initializeForm, renderProgress, renderReview, showFieldError, validateForm} from "./form.js";
import {initializeLocation} from "./location.js";

const screens = ["welcome", "equipment", "facility", "review", "processing", "clarification", "error", "report"];
const usageMessages = {
    assessment_limit: "The assessment limit has been reached. Please try again later.",
    assessment_unavailable: "Assessments are temporarily unavailable. Please try again later.",
};
const supported = Boolean(navigator.locks?.request && globalThis.crypto?.randomUUID);
const state = {
    tab: supported ? crypto.randomUUID().replaceAll("-", "") : "",
    screen: "welcome", draft: {}, generation: 0, countries: [],
};
const main = document.querySelector("#main");
const welcome = document.querySelector("#welcome").cloneNode(true);
const header = document.querySelector("#header");
const dialog = document.querySelector("#confirmation");
const dismiss = dialog.querySelector("#dismiss");
const confirm = dialog.querySelector("#confirm");
const errors = {
    unable_to_assess: ["Unable to assess", "There is not enough information to complete a preliminary technical assessment of this medical device.",
        "Edit information", "New assessment", "triangle-alert"],
    failed: ["Something went wrong", "We could not complete your assessment. Please try again.",
        "Back to review", "Try again", "circle-x"],
    connection: ["Connection lost", "Your internet connection was lost during the assessment. Please check your connection and try again.",
        "Back to review", "Try again", "wifi-off"],
};
const confirmations = {
    discard: ["Discard changes?", "Your information will be lost if you leave this assessment.", "Discard"],
    stop: ["Stop assessment?", "The assessment will stop, but your information will be kept.", "Stop"],
    leave: ["Leave this page?", "You have not downloaded your report. If you leave this page, the report will no longer be available.", "Leave"],
};
let disposeLocation;
let confirmAction;
let index = 0;
const entries = new Map();
let rollback;
let lastActivity = -Infinity;
let leaving = false;
let warningInstalled = false;

const assessment = createAssessment(state, {
    show, action, expired, failure, closeDialog, stopping, updateLeaveWarning,
});
history.replaceState({screen: "welcome", index}, "");

function show(screen, reason, push = false, focus = true) {
    const showInterruptedNotice = state.screen === "processing" && screen === "review" && usageMessages[reason];
    disposeLocation?.();
    disposeLocation = undefined;
    state.screen = screen;
    state.error = reason;
    header.hidden = screen === "welcome";
    const content = screen === "welcome" ? welcome.cloneNode(true) :
        document.querySelector("#view-" + screen).content.cloneNode(true);
    main.replaceChildren(content);
    for (const target of main.querySelectorAll("[data-icon]")) target.append(icon(target.dataset.icon));
    const progress = main.querySelector("[data-progress]");
    if (progress) renderProgress(progress);
    if (screen === "welcome") configureWelcome();
    if (screen === "equipment" || screen === "facility") configureForm(screen);
    if (screen === "review") {
        renderReview(main, state.draft, countryName());
        if (usageMessages[reason]) reviewMessage(reason);
    }
    if (screen === "clarification") assessment.clarification(main);
    if (screen === "error") renderError(reason);
    if (screen === "report") renderReport(main, state.report);
    const entry = {screen, reason, index: push ? ++index : index, interaction: state.interaction};
    entries.set(index, entry);
    if (push) history.pushState(entry, "");
    else history.replaceState(entry, "");
    if (focus) {
        if (showInterruptedNotice) {
            const notice = main.querySelector("#assessment-notice");
            notice.focus({preventScroll: true});
            notice.scrollIntoView({block: "end"});
        } else {
            window.scrollTo(0, 0);
            main.querySelector("h1").focus({preventScroll: true});
        }
    }
    updateLeaveWarning();
}

function configureWelcome() {
    main.querySelector("#copyright-year").textContent = new Date().getFullYear();
    const button = main.querySelector('[data-action="open"]');
    button.disabled = true;
    if (!supported) welcomeMessage("Please open donapt in an up-to-date web browser.");
    else if (!leaving) assessment.prepareBrowser().then(() => assessment.request("/availability"))
        .then(() => {
            if (button.isConnected && !leaving) button.disabled = false;
        }).catch(error => {
            if (button.isConnected && error.name !== "AbortError") {
                welcomeMessage(usageMessages[error.code] || usageMessages.assessment_unavailable);
            }
        });
}

function welcomeMessage(text, error = false) {
    const message = main.querySelector("#welcome-message");
    message.hidden = false;
    message.textContent = text;
    message.classList.toggle("error-text", error);
}

function reviewMessage(code) {
    const message = main.querySelector("#assessment-notice");
    message.textContent = usageMessages[code];
    message.hidden = false;
}

function countryName() {
    return state.countries.find(country => country.code === state.draft.country)?.name || "";
}

function configureForm(screen) {
    const form = initializeForm(main, state.draft, countryName());
    if (screen === "facility") {
        disposeLocation = initializeLocation(main, state.draft, state.countries, assessment.request, failure);
    }
    form.addEventListener("input", updateLeaveWarning);
    form.addEventListener("submit", event => {
        event.preventDefault();
        if (validateForm(form, state.draft)) show(screen === "equipment" ? "facility" : "review", undefined, true);
    });
}

function renderError(reason) {
    const [title, description, secondary, primary, graphic] = errors[reason];
    main.querySelector(".failure-icon").append(icon(graphic));
    main.querySelector("h1").textContent = title;
    main.querySelector(".failure p").textContent = description;
    main.querySelector('[data-action="recover-review"]').textContent = secondary;
    main.querySelector('[data-action="recover"]').textContent = primary;
}

async function action(button, operation, label) {
    if (button.disabled || leaving) return;
    button.disabled = true;
    const original = [...button.childNodes];
    if (label) button.replaceChildren(element("span", undefined, "spinner"), document.createTextNode(label));
    try {
        await operation();
    } catch (error) {
        failure(error);
    } finally {
        if (button.isConnected && !leaving) {
            button.disabled = false;
            button.replaceChildren(...original);
        }
    }
}

function failure(error) {
    if (error.name === "AbortError") return;
    if (error.status === 404 && state.interaction) return expired();
    if (error.code === "processing_capacity") {
        if (state.screen === "review") reviewMessage("assessment_unavailable");
        else show("review", "assessment_unavailable");
        return;
    }
    if (state.screen === "review" && usageMessages[error.code]) {
        reviewMessage(error.code);
        return;
    }
    if (state.screen === "welcome") {
        if (error.code === "session_in_use") {
            welcomeMessage("An assessment is already open in another tab. Please return to that tab.");
        } else welcomeMessage("Something went wrong. Please try again.", true);
        return;
    }
    if (error.status === 422 && state.screen === "review" && error.fields) {
        const fields = Object.keys(error.fields);
        const equipmentFields = ["manufacturer", "model", "equipment_condition", "equipment_notes"];
        show(fields.some(name => equipmentFields.includes(name)) ? "equipment" : "facility");
        let first;
        for (const name of fields) {
            const control = main.querySelector("[name=" + CSS.escape(name) + "]");
            if (!control) continue;
            showFieldError(control.closest(".field"), fieldMessage(error.fields[name], Number(control.dataset.limit)));
            first ||= control;
        }
        if (first) {
            first.focus();
            return;
        }
    }
    if (error.code === "location_reference_invalid") {
        state.draft.location_ref = null;
        show("facility");
        return;
    }
    state.connectionLost = error instanceof TypeError;
    assessment.stopPolling();
    closeDialog();
    show("error", state.connectionLost ? "connection" : "failed");
}

function reset() {
    assessment.shutdown();
    state.generation++;
    Object.assign(state, {
        interaction: null, csrf: null, draft: {}, snapshot: null, report: null, downloaded: false,
        submission: null, submittedForm: null, connectionLost: false, heartbeatPending: false,
    });
    lastActivity = -Infinity;
    closeDialog();
}

function expired() {
    reset();
    show("welcome");
}

async function begin(push) {
    if (!state.countries.length) {
        const result = await assessment.request("/countries");
        state.countries = result.countries;
    }
    await assessment.open();
    show("equipment", undefined, push);
}

async function leave(destination) {
    if (leaving) return;
    leaving = true;
    assessment.stopPolling();
    try {
        await assessment.abandon();
        reset();
        if (destination === "new") await begin(false);
        else show("welcome");
    } catch (error) {
        if (destination === "welcome" || !state.interaction || error.status === 404) {
            reset();
            show("welcome");
            if (destination === "new" && error.status !== 404) failure(error);
        } else failure(error);
    } finally {
        leaving = false;
        if (state.screen === "welcome") configureWelcome();
    }
}

function hasData() {
    return Boolean(state.snapshot || state.submission || Object.values(state.draft).some(Boolean));
}

function leaveKind() {
    if (state.snapshot?.state === "completed" && state.report) return state.downloaded ? null : "leave";
    return hasData() ? "discard" : null;
}

function requestLeave(destination) {
    if (leaving) return;
    const kind = leaveKind();
    if (!kind || (destination === "new" && state.error === "unable_to_assess")) return leave(destination);
    openDialog(kind, () => leave(destination));
}

function openDialog(kind, callback) {
    const [title, description, label] = confirmations[kind];
    confirmAction = callback;
    dialog.querySelector("#dialog-title").textContent = title;
    dialog.querySelector("#dialog-description").textContent = description;
    dismiss.disabled = false;
    confirm.disabled = false;
    confirm.textContent = label;
    if (!dialog.open) dialog.showModal();
}

function closeDialog() {
    if (dialog.open) dialog.close();
    confirmAction = null;
}

function stopping() {
    if (!dialog.open) openDialog("stop", assessment.cancel);
    if (confirm.disabled) return;
    dismiss.disabled = true;
    confirm.disabled = true;
    confirm.replaceChildren(element("span", undefined, "spinner"), document.createTextNode("Cancelling assessment..."));
}

function warnBeforeLeave(event) {
    event.preventDefault();
    event.returnValue = "";
}

function updateLeaveWarning() {
    const needed = Boolean(leaveKind());
    if (needed && !warningInstalled) window.addEventListener("beforeunload", warnBeforeLeave);
    if (!needed && warningInstalled) window.removeEventListener("beforeunload", warnBeforeLeave);
    warningInstalled = needed;
}

function noteActivity() {
    const now = performance.now();
    if (now - lastActivity < 1000) return;
    lastActivity = now;
    assessment.explicitActivity();
}

dismiss.addEventListener("click", closeDialog);
dialog.addEventListener("cancel", event => {
    event.preventDefault();
    if (!confirm.disabled) closeDialog();
});
confirm.addEventListener("click", () => {
    if (!confirmAction || confirm.disabled) return;
    const callback = confirmAction;
    if (callback === assessment.cancel) {
        stopping();
        callback().catch(failure);
    } else {
        closeDialog();
        callback();
    }
});
document.querySelector("#home").addEventListener("click", event => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    requestLeave("welcome");
});

main.addEventListener("input", noteActivity);
main.addEventListener("click", event => {
    if (event.target.closest('[role="option"]')) noteActivity();
    const button = event.target.closest("button[data-action]");
    if (!button || leaving || button.disabled) return;
    noteActivity();
    switch (button.dataset.action) {
        case "open":
            main.querySelector("#welcome-message").hidden = true;
            action(button, () => begin(true), "Starting assessment...");
            break;
        case "back":
            if (state.screen === "equipment") requestLeave("welcome");
            else {
                const target = state.screen === "facility" ? "equipment" : "facility";
                const prior = entries.get(index - 1);
                if (prior?.interaction === state.interaction && prior.screen === target) history.back();
                else show(target);
            }
            break;
        case "edit-equipment": show("equipment", undefined, true); break;
        case "edit-facility": show("facility", undefined, true); break;
        case "start": action(button, assessment.submit, "Starting assessment..."); break;
        case "stop": openDialog("stop", assessment.cancel); break;
        case "recover-review": show("review"); break;
        case "recover":
            if (state.error === "unable_to_assess") requestLeave("new");
            else action(button, assessment.retry);
            break;
        case "new": requestLeave("new"); break;
        case "download": assessment.download(button); break;
    }
});

window.addEventListener("popstate", event => {
    const entry = event.state;
    if (rollback) {
        const kind = rollback;
        rollback = undefined;
        openDialog(kind, () => leave("welcome"));
        return;
    }
    if (!entry || !screens.includes(entry.screen)) return;
    if (!state.interaction) {
        index = entry.index;
        show("welcome");
        return;
    }
    const canReturnToForm = ["equipment", "facility", "review"].includes(state.screen);
    if (entry.interaction === state.interaction && canReturnToForm &&
        ["equipment", "facility", "review"].includes(entry.screen)) {
        index = entry.index;
        show(entry.screen);
        noteActivity();
        return;
    }
    const kind = leaveKind();
    if (kind && index !== entry.index) {
        rollback = kind;
        history.go(index - entry.index);
    } else {
        index = entry.index;
        leave("welcome");
    }
});

window.addEventListener("pagehide", () => {
    assessment.abandon(true).catch(() => {});
    reset();
});
window.addEventListener("pageshow", event => {
    if (event.persisted) show("welcome");
});

show("welcome", undefined, false, false);
