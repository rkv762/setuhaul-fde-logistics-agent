// Shared API client for the SetuHaul demo site. Used by both driver.html
// and coordinator.html so they talk to the SAME per-session backend state
// (the AgentCore deployment keeps one throwaway SQLite copy per
// session_id) -- without this, a coordinator page opened separately from
// the driver page would see an empty, unrelated session instead of the
// same bookings/escalations the driver just created.
//
// The two pages share the session purely through localStorage: whichever
// page runs first creates a session_id and stores it here; the other page
// reads it back on load and reuses it, so they always end up pointed at
// the same backend session on the same origin.
window.SetuHaul = (function () {
  var ENDPOINT = "https://trp3zlehzf5whxowhgpysiiuwi0ndgfi.lambda-url.ap-southeast-2.on.aws/";
  var API_KEY = "REPLACE_WITH_YOUR_OWN_API_KEY";
  var STORAGE_KEY = "setuhaul_demo_state";

  function readStore() {
    try {
      return JSON.parse(localStorage.getItem(STORAGE_KEY) || "{}");
    } catch (e) {
      return {};
    }
  }
  function writeStore(patch) {
    try {
      var cur = readStore();
      Object.assign(cur, patch);
      localStorage.setItem(STORAGE_KEY, JSON.stringify(cur));
    } catch (e) {}
  }

  var sessionId = readStore().sessionId || null;

  async function callApi(body) {
    var payload = Object.assign({}, body);
    if (sessionId) payload.session_id = sessionId;
    var res = await fetch(ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Api-Key": API_KEY },
      body: JSON.stringify(payload),
    });
    var data = await res.json().catch(function () {
      return null;
    });
    if (!res.ok) {
      throw new Error((data && (data.error || data.message)) || "HTTP " + res.status);
    }
    if (data && data.session_id && data.session_id !== sessionId) {
      sessionId = data.session_id;
      writeStore({ sessionId: sessionId });
    }
    return data;
  }

  function resetSession() {
    sessionId = null;
    writeStore({ sessionId: null, driverHistories: {}, authenticatedDrivers: {} });
  }

  function el(tag, cls, text) {
    var n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text !== undefined) n.textContent = text;
    return n;
  }

  function formatClock(ts) {
    return ts ? "clock " + ts.slice(0, 16).replace("T", " ") : "clock —";
  }

  return {
    callApi: callApi,
    el: el,
    readStore: readStore,
    writeStore: writeStore,
    resetSession: resetSession,
    formatClock: formatClock,
    get sessionId() {
      return sessionId;
    },
  };
})();
