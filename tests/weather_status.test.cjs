const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../app.js"), "utf8");
const now = Date.parse("2026-11-27T12:00:00Z");

async function loadStatus(metadata) {
  const elements = new Map();
  const fetchCalls = [];
  const sources = new Map();
  const layers = new Map();
  const context = vm.createContext({
    Date: class extends Date { static now() { return now; } },
    document: {
      getElementById(id) {
        if (!elements.has(id)) elements.set(id, { textContent: "", addEventListener() {} });
        return elements.get(id);
      },
      querySelectorAll() { return []; }
    },
    maplibregl: {
      Map: class {
        addControl() {}
        on() {}
        getSource(id) { return sources.get(id); }
        addSource(id, definition) { sources.set(id, definition); }
        getLayer(id) { return layers.get(id); }
        addLayer(layer) { layers.set(layer.id, layer); }
      },
      NavigationControl: class {},
      TerrainControl: class {},
      Popup: class {},
    },
    async fetch(url, options) {
      fetchCalls.push([url, options.cache]);
      return { ok: true, async json() {
        return { metadata, features: [{ properties: { temp_atual: 20 } }, { properties: {} }] };
      } };
    }
  });
  vm.runInContext(app, context);
  await vm.runInContext("loadGeoJSON()", context);
  assert.deepEqual(fetchCalls, [["data/minas_gerais_municipios.geojson", "no-cache"]]);
  assert.ok(sources.has("mg-municipios"), "the weather overlay still renders");
  return [elements.get("status-banner").textContent, elements.get("last-updated").textContent];
}

test("labels a saved partial snapshot past its expected refresh window", async () => {
  const [status, date] = await loadStatus({
    atualizado_em: "2026-11-27T04:00:00Z",
    municipios_atualizados_com_sucesso: 1,
    status_ultima_coleta: "parcial",
  });
  assert.match(status, /Dados desatualizados.*Coleta parcial: 1\/2/);
  assert.match(date, /27\/11\/2026.*horário de Brasília/);
});

test("does not present geometry without metadata as updated", async () => {
  const [status, date] = await loadStatus({});
  assert.match(status, /Nenhuma coleta meteorológica confirmada/);
  assert.match(date, /--/);
});

test("marks a complete fresh snapshot as neither stale nor partial", async () => {
  const [status] = await loadStatus({
    atualizado_em: "2026-11-27T10:00:00Z",
    municipios_atualizados_com_sucesso: 2,
    status_ultima_coleta: "ok",
  });
  assert.match(status, /^2\/2 municípios/);
});
