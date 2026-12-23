// Offline conversion of us-atlas 3.0.1. See SOURCES.md for inputs and provenance.
const {readFileSync, writeFileSync} = require("node:fs");
const {join} = require("node:path");
const {createHash} = require("node:crypto");

const source = process.argv[2];
const frontend = join(__dirname, "../frontend");
const data = readFileSync(join(source, "states-albers-10m.json"));
if (createHash("sha256").update(data).digest("hex") !== "6e7bb086a3c791490361968a3094f377f7726c5d0c4900fec03cc42db2305a3d") {
  throw new Error("Expected the us-atlas 3.0.1 Albers state boundaries");
}

const atlas = JSON.parse(data);
const {jurisdictions} = JSON.parse(readFileSync(join(frontend, "coverage.json")));
const {translate, scale} = atlas.transform;
// TopoJSON arcs are delta-encoded. Shared borders must round to identical points.
const arcs = atlas.arcs.map(arc => {
  const total = [0, 0];
  return arc.map(point => point.map((delta, i) => {
    total[i] += delta;
    return Math.round((total[i] * scale[i] + translate[i]) * 10) / 10;
  }).join(","));
});
function pathForRing(ring) {
  const points = [];
  for (const index of ring) {
    if (points.length) points.pop();
    points.push(...(index < 0 ? arcs[~index].slice().reverse() : arcs[index]));
  }
  return "M" + points.slice(0, -1).join(" ") + "Z";
}
const paths = {};
for (const {code, name} of jurisdictions) {
  const state = atlas.objects.states.geometries.find(g => g.properties.name === name);
  if (!state) throw new Error("Missing state boundary for " + code);
  const rings = state.type === "Polygon" ? state.arcs : state.arcs.flat();
  paths[code] = rings.map(pathForRing).join("");
}
if (Object.keys(paths).length !== 51) throw new Error("Expected all states and DC");
writeFileSync(join(frontend, "us-states.json"), JSON.stringify({
  source: "U.S. Census Bureau 2017 cartographic boundaries via us-atlas 3.0.1, Albers projection",
  license: readFileSync(join(source, "LICENSE"), "utf8"),
  paths,
}, null, 2) + "\n");
