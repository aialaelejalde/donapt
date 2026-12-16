/*
Manages location autocomplete, suggestions
and destination selection.
*/

import {element, icon, showFieldError} from "./form.js";

export function initializeLocation(screen, draft, countries, request, onError) {
    const country = screen.querySelector("#country");
    const locality = screen.querySelector("#locality");
    const warning = screen.querySelector("#location-warning");
    const indicator = screen.querySelector("#search-icon");
    const live = screen.querySelector("#search-status");
    let timer;
    let version = 0;
    let pending;
    let localityFocused = false;
    const countryList = setupOptions(country, screen.querySelector("#country-options"));
    const localityList = setupOptions(locality, screen.querySelector("#locality-options"));

    function searching(active) {
        live.textContent = active ? "Searching..." : "";
        indicator.replaceChildren(active ? element("span", undefined, "spinner") : icon("search"));
    }

    function updateWarning() {
        warning.hidden = localityFocused || !locality.value.trim() || Boolean(draft.location_ref);
    }

    function invalidateSearch() {
        version++;
        clearTimeout(timer);
        pending?.abort();
        localityList.close();
        searching(false);
    }

    function clearLocality() {
        invalidateSearch();
        draft.locality = "";
        draft.location_ref = null;
        locality.value = "";
        updateWarning();
        showFieldError(locality.closest(".field"));
    }

    function showCountries(filter) {
        const query = filter ? country.value.trim().toLowerCase() : "";
        countryList.show(countries.filter(item => item.name.toLowerCase().includes(query)), item => item.name,
            item => {
                if (draft.country !== item.code) clearLocality();
                draft.country = item.code;
                country.value = item.name;
                locality.disabled = false;
                showFieldError(country.closest(".field"));
            });
    }

    function scheduleSearch() {
        invalidateSearch();
        draft.location_ref = null;
        const query = locality.value.trim();
        updateWarning();
        if ([...query].length < 3 || [...query].length > 200) return;
        searching(true);
        const searchVersion = version;
        const code = draft.country;
        timer = setTimeout(async () => {
            pending = new AbortController();
            try {
                const params = new URLSearchParams({country: code, q: query});
                const result = await request("/locations?" + params, {signal: pending.signal});
                if (searchVersion !== version) return;
                if (document.activeElement !== locality) return;
                localityList.show(result.candidates, candidate => {
                    const row = element("span", candidate.name);
                    const region = [candidate.admin2, candidate.admin1, candidate.country].filter(Boolean).join(", ");
                    row.append(element("small", region));
                    return row;
                }, async candidate => {
                    try {
                        const confirmed = await request("/locations/confirm", {
                            body: {search_id: result.search_id, candidate_id: candidate.id},
                        });
                        if (searchVersion !== version) return;
                        draft.locality = confirmed.display.name;
                        draft.location_ref = confirmed.location_ref;
                        locality.value = draft.locality;
                        updateWarning();
                        showFieldError(locality.closest(".field"));
                    } catch (error) {
                        if (searchVersion === version && error.status === 404) onError(error);
                    }
                });
            } catch (error) {
                if (searchVersion === version && error.status === 404) onError(error);
            } finally {
                if (searchVersion === version) {
                    searching(false);
                }
            }
        }, 400);
    }

    country.addEventListener("input", () => {
        if (draft.country) clearLocality();
        draft.country = "";
        locality.disabled = true;
        showCountries(true);
    });
    country.addEventListener("focus", () => showCountries(false));
    country.addEventListener("click", () => showCountries(!draft.country));
    country.addEventListener("keydown", event => {
        if (event.key === "ArrowDown" && country.getAttribute("aria-expanded") === "false") showCountries(!draft.country);
    });
    locality.addEventListener("input", scheduleSearch);
    locality.addEventListener("focus", () => {
        localityFocused = true;
        updateWarning();
        if (draft.locality && !draft.location_ref) scheduleSearch();
    });
    locality.addEventListener("blur", () => {
        localityFocused = false;
        updateWarning();
    });
    locality.disabled = !draft.country;
    updateWarning();
    searching(false);

    return invalidateSearch;
}

function setupOptions(input, list) {
    let choose;
    let items = [];
    let selected = -1;

    function close() {
        list.hidden = true;
        input.setAttribute("aria-expanded", "false");
        input.removeAttribute("aria-activedescendant");
        selected = -1;
    }

    function select(index) {
        const item = items[index];
        close();
        choose(item);
    }

    input.addEventListener("blur", close);
    input.addEventListener("keydown", event => {
        if (list.hidden) return;
        if (event.key === "Escape") {
            event.preventDefault();
            close();
        } else if (event.key === "Enter") {
            event.preventDefault();
            if (selected >= 0) select(selected);
        } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
            event.preventDefault();
            selected = event.key === "ArrowDown" ? Math.min(items.length - 1, selected + 1)
                : selected <= 0 ? items.length - 1 : selected - 1;
            for (const [index, option] of [...list.children].entries()) {
                option.setAttribute("aria-selected", String(index === selected));
            }
            const option = list.children[selected];
            input.setAttribute("aria-activedescendant", option.id);
            option.scrollIntoView({block: "nearest"});
        }
    });
    return {
        close,
        show(values, label, onSelect) {
            close();
            items = values;
            choose = onSelect;
            list.replaceChildren(...values.map((item, index) => {
                const option = element("li");
                option.id = list.id + "-" + index;
                option.setAttribute("role", "option");
                option.setAttribute("aria-selected", "false");
                option.append(label(item));
                option.addEventListener("mousedown", event => event.preventDefault());
                option.addEventListener("click", () => select(index));
                return option;
            }));
            list.hidden = !values.length;
            input.setAttribute("aria-expanded", String(!list.hidden));
        },
    };
}
