// Geometry is local. Only coverage.json can make a state available.
async function loadCoverageMap() {
  const svg = document.getElementById("us-map");
  const summary = document.getElementById("map-summary");
  function part(tag, attributes, text) {
    const element = document.createElementNS(svg.namespaceURI, tag);
    for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
    if (text) element.textContent = text;
    return element;
  }

  try {
    const [{ paths }, { jurisdictions }] = await Promise.all(
      ["./us-states.json", "./coverage.json"].map(async url => {
        const response = await fetch(url, url === "./coverage.json" ? {cache: "no-cache"} : {});
        if (!response.ok) throw new Error();
        return response.json();
      })
    );
    if (jurisdictions.length !== 51 || new Set(jurisdictions.map(state => state.code)).size !== 51) throw new Error();

    const map = document.createDocumentFragment();
    const monitored = [];
    // Interior text anchors for states with room in the local Albers geometry.
    // Small states keep the same shading, tooltip, accessible name and link.
    const labels = {
      AK: [107, 536], AL: [672, 446], AR: [562, 396], AZ: [205, 401], CA: [56, 241],
      CO: [332, 299], FL: [790, 547], GA: [740, 439], IA: [540, 238], ID: [205, 176], IL: [612, 278],
      IN: [667, 282], KS: [457, 319], KY: [707, 325], ME: [922, 103], MI: [684, 210], MN: [523, 131], MO: [560, 323],
      MS: [618, 449], MT: [293, 107], NC: [801, 352], ND: [428, 112], NE: [426, 241],
      NM: [312, 403], NV: [138, 249], NY: [844, 179], OH: [724, 258], OK: [475, 390],
      OR: [103, 139], PA: [805, 235], SC: [787, 402], SD: [430, 186], TN: [677, 371],
      TX: [432, 484], UT: [230, 274], VA: [809, 314], WA: [126, 80], WI: [589, 163], WY: [308, 204],
    };
    for (const state of jurisdictions) {
      const {code, name, status} = state;
      if (!/^[A-Z]{2}$/.test(code) || !paths[code]) throw new Error();
      const path = part("path", {d: paths[code], "data-state": code});
      const demo = isDemo && status === "demo" && validCoverageDate(state.last_success);
      // Shading follows the collection schedule, including before the first successful run.
      // Older snapshots only identified validated live feeds.
      const scheduled = isCollectionScheduled(state);
      const legacy = state.collection_enabled === undefined && isLiveCoverage(state);
      if (!demo && !scheduled && !legacy) {
        // Keep the tooltip but skip unavailable states in keyboard navigation.
        path.setAttribute("aria-hidden", "true");
        path.append(part("title", {}, name + " · Not monitored"));
        map.append(path);
        continue;
      }
      monitored.push({code, name, demo});
      const title = name + (demo ? " · Demo data" : " · Coverage details");
      const link = part("a", {href: "./coverage.html#state-" + code, "aria-label": title});
      link.append(part("title", {}, title), path);
      if (labels[code]) {
        const [x, y] = labels[code];
        link.append(part("text", {x, y, "aria-hidden": "true"}, code));
      }
      map.append(link);
    }

    svg.replaceChildren(map);
    svg.removeAttribute("hidden");
    const swatch = document.createElement("span");
    swatch.className = "legend";
    if (!monitored.length) {
      summary.textContent = "No confirmed coverage in this snapshot.";
    } else if (monitored.every(s => s.demo)) {
      swatch.textContent = "Demo data";
      const sample = document.createElement("span");
      sample.append(swatch, " ", new Intl.ListFormat("en").format(monitored.map(s => s.name)));
      summary.replaceChildren(sample);
    } else {
      const unit = monitored.some(s => s.code === "DC") ? "jurisdiction" : "state";
      swatch.textContent = monitored.length + " " + unit + (monitored.length === 1 ? "" : "s") + " monitored";
      summary.replaceChildren(swatch);
      if (monitored.length < jurisdictions.length) {
        const unshaded = document.createElement("span");
        unshaded.className = "legend unshaded";
        unshaded.textContent = "Not monitored";
        summary.append(unshaded);
      }
    }
  } catch {
    summary.textContent = "Map unavailable. See the coverage page for state details.";
  }
}

void loadCoverageMap();
