/*
Manages communication with the backend during the assessment,
including model clarifications, cancellation, errors and report download.
*/

import {element, fieldMessage, icon, payload, radioChoices, showFieldError, validateForm} from "./form.js";

const endpoint = "/api/v1";
const pause = delay => new Promise(resolve => setTimeout(resolve, delay));
const terminal = ["cancelled", "failed", "unable_to_assess", "paused"];
const reportStatus = {
    "Incompatible": ["critical", "circle-x"],
    "Potential risk": ["warning", "triangle-alert"],
    "Not confirmed": ["pending", "circle-help"],
    "Compatible": ["positive", "circle-check"],
    "Incompatibilities identified": ["critical", "circle-x"],
    "Further assessment required": ["pending", "circle-help"],
    "No incompatibilities identified": ["positive", "circle-check"],
};
const categoryOrder = ["Power supply", "Environmental conditions", "Infrastructure and installation",
    "Accessories and consumables", "Maintenance and spare parts", "Cleaning and reprocessing",
    "Staff training", "Equipment condition and service life"];

export function createAssessment(state, view) {
    let pendingClarification;
    let clarificationError;
    let pollTimer;
    let heartbeatTimer;
    let opening;
    let pollVersion = 0;

    async function request(path, {body, method, key, signal, keepalive, pdf} = {}) {
        const generation = state.generation;
        const headers = {"X-Tab-Id": state.tab};
        if (state.csrf) headers["X-CSRF-Token"] = state.csrf;
        if (key) headers["Idempotency-Key"] = key;
        if (body !== undefined) headers["Content-Type"] = "application/json";
        const response = await fetch(endpoint + path, {
            method: method || (body === undefined ? "GET" : "POST"),
            headers, body: body === undefined ? undefined : JSON.stringify(body), signal, keepalive,
        });
        const data = pdf && response.ok || response.status === 204 ? null : await response.json().catch(() => null);
        if (generation !== state.generation) throw new DOMException("Stale response", "AbortError");
        if (!response.ok) {
            const error = data?.error;
            throw Object.assign(new Error(error?.code || "http_error"), {
                code: error?.code, status: response.status, fields: error?.field_errors,
            });
        }
        if (pdf || response.status === 204) return response;
        if (!data) throw new Error("Missing API response");
        return data;
    }

    async function prepareBrowser() {
        if (!opening) {
            opening = navigator.locks.request("donapt-browser-cookie", async () => {
                const response = await fetch("/", {headers: {"X-Donapt-Bootstrap": "1"}, cache: "no-store"});
                if (response.status !== 204) throw new Error("Browser bootstrap failed");
            }).finally(() => {
                opening = null;
            });
        }
        return opening;
    }

    async function open() {
        await prepareBrowser();
        let data;
        try {
            data = await request("/session", {method: "POST"});
        } catch (error) {
            if (error.code !== "invalid_browser_cookie") throw error;
            opening = null;
            await prepareBrowser();
            data = await request("/session", {method: "POST"});
        }
        state.interaction = data.interaction_id;
        state.csrf = data.csrf_token;
        startHeartbeat();
    }

    function startHeartbeat() {
        clearInterval(heartbeatTimer);
        heartbeatTimer = setInterval(async () => {
            if (state.heartbeatPending || !state.interaction || state.connectionLost) return;
            if (state.snapshot && !["completed", ...terminal, "awaiting_clarification"].includes(state.snapshot.state)) return;
            state.heartbeatPending = true;
            const generation = state.generation;
            try {
                await request("/session/heartbeat", {method: "POST"});
            } catch (error) {
                if (error.status === 404 && generation === state.generation) view.expired();
            } finally {
                if (generation === state.generation) state.heartbeatPending = false;
            }
        }, 60000);
    }

    function explicitActivity() {
        if (!terminal.includes(state.snapshot?.state) || !state.interaction || state.connectionLost) return;
        request("/session/heartbeat?activity=explicit", {method: "POST"}).catch(error => {
            if (error.status === 404) view.expired();
        });
    }

    function stopPolling() {
        pollVersion++;
        clearTimeout(pollTimer);
    }

    function poll(snapshot) {
        const version = pollVersion;
        pollTimer = setTimeout(async () => {
            try {
                const next = await request(path(snapshot));
                if (version === pollVersion) await showState(next);
            } catch (error) {
                if (version === pollVersion) view.failure(error);
            }
        }, snapshot.poll_after_ms ?? 2000);
    }

    async function showState(snapshot) {
        stopPolling();
        state.snapshot = snapshot;
        if (snapshot.state === "running") {
            if (state.screen !== "processing") view.show("processing");
            poll(snapshot);
        } else if (snapshot.cancellation_pending) {
            if (state.screen !== "processing") view.show("processing");
            view.stopping();
            poll(snapshot);
        } else {
            view.closeDialog();
            if (snapshot.state === "awaiting_clarification") view.show("clarification");
            else if (snapshot.state === "cancelled" || snapshot.state === "paused") view.show("review", snapshot.usage_error);
            else if (snapshot.state === "completed") {
                const report = await request(snapshot.report_url.slice(endpoint.length));
                state.report = report;
                view.show("report");
            } else view.show("error", snapshot.state);
        }
    }

    async function submit() {
        const values = payload(state.draft);
        const formKey = JSON.stringify([values.form, values.location_ref]);
        if (pendingClarification && formKey === state.submittedForm) {
            try {
                await sendClarification(pendingClarification);
            } catch (error) {
                if (error.status !== 422) throw error;
                clarificationError = error;
                await showState(state.snapshot);
            }
            return;
        }
        if (state.submission) {
            await sendSubmission(state.submission);
            state.connectionLost = false;
            if (state.submittedForm === formKey) return showState(state.snapshot);
        }
        let snapshot = state.snapshot;
        if (snapshot && state.connectionLost) snapshot = state.snapshot = await request(path(snapshot));
        state.connectionLost = false;
        if (snapshot && state.submittedForm !== formKey) {
            if (snapshot.state === "running") {
                snapshot = await request(path(snapshot) + "/cancel", {body: {attempt_id: snapshot.attempt_id}});
                state.snapshot = snapshot;
            }
            while (snapshot.cancellation_pending) {
                const generation = state.generation;
                await pause(snapshot.poll_after_ms ?? 2000);
                if (state.generation !== generation) return;
                snapshot = state.snapshot = await request(path(snapshot));
            }
        }
        const action = {
            path: snapshot ? path(snapshot) + "/resubmit" : "/evaluations",
            body: snapshot ? {...values, attempt_id: snapshot.attempt_id} : values,
            key: crypto.randomUUID(),
            formKey,
        };
        state.submission = action;
        await sendSubmission(action);
        await showState(state.snapshot);
    }

    async function sendSubmission(action) {
        try {
            state.snapshot = await request(action.path, {body: action.body, key: action.key});
            state.submittedForm = action.formKey;
            state.submission = null;
            pendingClarification = null;
        } catch (error) {
            if ((error.status && error.status < 500) || (error.code === "processing_capacity" && !action.uncertain)) {
                state.submission = null;
            } else if (error.code !== "processing_capacity") {
                action.uncertain = true;
            }
            throw error;
        }
    }

    async function retry() {
        state.connectionLost = false;
        if (state.submission) {
            await sendSubmission(state.submission);
            return showState(state.snapshot);
        }
        if (!state.snapshot) return submit();
        let snapshot = await request(path(state.snapshot));
        if (snapshot.state === "failed") {
            snapshot = await request(path(snapshot) + "/retry", {body: {attempt_id: snapshot.attempt_id}});
        }
        await showState(snapshot);
    }

    async function cancel() {
        stopPolling();
        const snapshot = state.snapshot;
        await showState(await request(path(snapshot) + "/cancel", {body: {attempt_id: snapshot.attempt_id}}));
    }

    async function sendClarification(answer) {
        const result = await request(answer.path, {body: answer.body});
        pendingClarification = null;
        await showState(result);
    }

    function clarification(screen) {
        const snapshot = state.snapshot;
        const group = screen.querySelector("#model-options");
        const other = screen.querySelector("#other-model");
        const form = screen.querySelector("form");
        const choices = snapshot.clarification.options.map(({model}, index) => [String(index), model]);
        group.append(radioChoices("choice", [...choices, ["other", "Other model or version"], ["unknown", "I don't know"]]));
        if (clarificationError && pendingClarification) {
            const previous = pendingClarification.body;
            const value = previous.choice === "detected" ? choices.find(([_, model]) => model === previous.model)?.[0]
                : previous.choice;
            const radio = [...group.querySelectorAll("input")].find(input => input.value === value);
            if (radio) radio.checked = true;
            if (value === "other") {
                other.hidden = false;
                form.elements.full_model.value = previous.model;
            }
            showFieldError(value === "other" ? other : group, fieldMessage(clarificationError.fields?.model));
            clarificationError = null;
            pendingClarification = null;
        }
        form.addEventListener("change", () => {
            const value = new FormData(form).get("choice");
            other.hidden = value !== "other";
            showFieldError(group);
            if (other.hidden) showFieldError(other);
        });
        form.addEventListener("input", event => {
            if (event.target.name === "full_model" && other.querySelector(".field-error")) validateForm(form, {});
        });
        form.addEventListener("submit", event => {
            event.preventDefault();
            const value = new FormData(form).get("choice");
            if (!value) {
                showFieldError(group, fieldMessage("required"));
                group.querySelector("input").focus();
                return;
            }
            if (!validateForm(form, {})) return;
            const body = {attempt_id: snapshot.attempt_id, choice: value};
            if (value === "other") body.model = new FormData(form).get("full_model").trim();
            else if (value !== "unknown") {
                body.choice = "detected";
                body.model = choices[Number(value)][1];
            }
            view.action(form.querySelector("button"), async () => {
                const answer = {path: path(snapshot) + "/clarifications/" + snapshot.clarification.id + "/answer", body};
                try {
                    await sendClarification(answer);
                } catch (error) {
                    if (error.code === "processing_capacity") pendingClarification = answer;
                    if (error.status !== 422) throw error;
                    const target = value === "other" ? other : group;
                    showFieldError(target, fieldMessage(error.fields?.model));
                    target.querySelector("input").focus();
                }
            });
        });
    }

    async function download(button) {
        const errorMessage = document.querySelector("#pdf-error");
        errorMessage.hidden = true;
        await view.action(button, async () => {
            try {
                const response = await request(path(state.snapshot) + "/report.pdf", {pdf: true});
                const pdf = await response.blob();
                if (pdf.type !== "application/pdf" || !pdf.size || !button.isConnected) throw new Error("PDF unavailable");
                const filename = /filename="([^"]+)"/i.exec(response.headers.get("Content-Disposition") || "")?.[1];
                const url = URL.createObjectURL(pdf);
                const link = element("a");
                link.href = url;
                link.download = filename || "donapt.pdf";
                document.body.append(link);
                link.click();
                link.remove();
                setTimeout(() => URL.revokeObjectURL(url), 30000);
                state.downloaded = true;
                view.updateLeaveWarning();
            } catch (error) {
                if (error.name !== "AbortError") errorMessage.hidden = false;
            }
        }, "Preparing report...");
    }

    function abandon(keepalive = false) {
        if (!state.interaction) return Promise.resolve();
        return request("/session/abandon", {body: {interaction_id: state.interaction}, keepalive});
    }

    function shutdown() {
        stopPolling();
        clearInterval(heartbeatTimer);
        pendingClarification = null;
        clarificationError = null;
    }

    return {request, prepareBrowser, open, submit, retry, cancel, clarification, download,
        explicitActivity, abandon, shutdown, stopPolling};
}

function path(snapshot) {
    return "/evaluations/" + snapshot.id;
}

export function renderReport(screen, report) {
    screen.querySelector("#report-location").textContent = report.location;
    const sections = document.querySelector("#report-sections").content.cloneNode(true);
    for (const [label, field] of [["Manufacturer", "manufacturer"], ["Model", "model"],
        ["Equipment type", "equipment_type"], ["Reported condition", "reported_condition"]]) {
        const block = element("div");
        block.append(element("dt", label), element("dd", report[field]));
        sections.querySelector("dl").append(block);
    }
    const description = sections.querySelector(".equipment-description");
    description.hidden = !report.equipment_description;
    description.textContent = report.equipment_description || "";
    sections.querySelector(".overall").append(statusBadge(report.outcome, false));
    sections.querySelector(".summary").textContent = report.assessment_summary;
    sections.querySelector(".notice").textContent = report.notice;
    for (const category of [...report.categories].sort((a, b) => categoryOrder.indexOf(a.name) - categoryOrder.indexOf(b.name))) {
        const card = element("section", undefined, "card");
        card.append(element("h3", category.name));
        const statuses = ["Incompatible", "Potential risk", "Not confirmed", "Compatible"];
        for (const finding of [...category.findings].sort((a, b) => statuses.indexOf(a.status) - statuses.indexOf(b.status))) {
            const row = element("section", undefined, "finding");
            const heading = element("div", undefined, "heading-row");
            heading.append(element("h4", finding.name), statusBadge(finding.status, true));
            const requirements = element("dl");
            requirements.append(element("dt", "Equipment requirements"), element("dd", finding.equipment_requirements),
                element("dt", "Assessment"), element("dd", finding.assessment));
            row.append(heading, requirements);
            card.append(row);
        }
        sections.querySelector(".category-cards").append(card);
    }
    const recommendations = sections.querySelector(".recommendations");
    recommendations.hidden = !report.recommended_actions.length;
    recommendations.querySelector("ul").append(...report.recommended_actions.map(text => element("li", text)));
    const sources = sections.querySelector(".sources");
    const list = sources.querySelector("ul");
    for (const source of report.sources) {
        let url;
        try { url = new URL(source.url); } catch { continue; }
        if (!["http:", "https:"].includes(url.protocol)) continue;
        const item = element("li");
        const link = element("a");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener";
        link.append(icon("file-text"), element("span", source.title), icon("external-link"));
        item.append(link);
        list.append(item);
    }
    sources.hidden = !list.children.length;
    screen.querySelector("#report-content").append(sections);
}

function statusBadge(label, filled) {
    const [color, graphic] = reportStatus[label] || ["pending", "circle-help"];
    const badge = element("span", undefined, (filled ? "badge " : "result-status ") + color);
    badge.append(icon(graphic), element("span", label));
    return badge;
}
