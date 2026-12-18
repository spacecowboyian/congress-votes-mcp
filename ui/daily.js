import { App } from "@modelcontextprotocol/ext-apps";
import { renderDaily } from "./daily-view.js";

const app = new App({ name: "Congress Votes daily dashboard", version: "0.1.0" });
const API = "https://congress-votes-mcp.congress-votes-mcp.workers.dev/v1/votes";
const $ = id => document.getElementById(id);
const easternDay = () => {
  const parts = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", year: "numeric", month: "2-digit", day: "2-digit" }).formatToParts(new Date()).map(x => [x.type, x.value]));
  return `${parts.year}-${parts.month}-${parts.day}`;
};
let selectedDate = easternDay();
let selectedChamber = "";
let active = false;
let timer;
let requestId = 0;
const expanded = new Set();
$("date").value = selectedDate;

function render(data) { active = renderDaily(document, data, selectedDate, selectedChamber, expanded); }
async function poll() {
  const id = ++requestId;
  const day = selectedDate, chamber = selectedChamber;
  clearTimeout(timer);
  try {
    const query = new URLSearchParams({ date: day });
    if (chamber) query.set("chamber", chamber);
    const response = await fetch(`${API}?${query}`, { cache: "no-store" });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    if (id === requestId) render(data);
  } catch (error) {
    if (id === requestId) { $("health").textContent = `Connection unavailable · ${error.message}`; $("health").classList.add("warn"); }
  } finally {
    if (id === requestId && selectedDate === easternDay()) timer = setTimeout(poll, active && document.visibilityState !== "hidden" ? 5000 : 30000);
  }
}
$("date").addEventListener("change", event => { if (event.target.value) { selectedDate = event.target.value; poll(); } });
$("chamber").addEventListener("change", event => { selectedChamber = event.target.value; poll(); });
app.ontoolinput = ({ arguments: input }) => {
  selectedDate = input?.date || easternDay(); selectedChamber = input?.chamber || "";
  $("date").value = selectedDate; $("chamber").value = selectedChamber;
  poll();
};
app.ontoolresult = result => render(result.structuredContent);
app.connect().then(poll).catch(() => { $("health").textContent = "Connection unavailable"; });
document.addEventListener("visibilitychange", () => { if (document.visibilityState === "visible" && selectedDate === easternDay()) poll(); });
