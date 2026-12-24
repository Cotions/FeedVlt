import { useCallback, useEffect, useRef, useState } from "react";
import { getUpdate, checkUpdate, installUpdate, saveUpdateAuto } from "./api";

const STATUS_EVERY  = 5 * 60 * 1000;   // reads what the backend knows; only the backend asks GitHub, once a day
const RESTART_LIMIT = 120 * 1000;
const OFFLINE = "Request failed: is the backend running?";

const wait = ms => new Promise(done => setTimeout(done, ms));

/* The app's own updates. `status` is the backend's answer (null until the
   first one), `restart` is set while the backend is being replaced:
   "waiting", or "lost" when it did not come back. */
export function useUpdates() {
  const [status,   setStatus]   = useState(null);
  const [checking, setChecking] = useState(false);
  const [restart,  setRestart]  = useState(null);
  const following = useRef(false);

  // An update under way: watch it until the new version answers, then load the
  // new version's own page. The old one answering again without a step under
  // way means it failed, and says why in `error`.
  const follow = useCallback(async from => {
    if (following.current) return;
    following.current = true;
    let goneSince = null;
    for (;;) {
      await wait(goneSince ? 1000 : 500);
      let s = null;
      try { s = await getUpdate(); } catch { /* restarting */ }
      if (s?.phase && s.phase !== "restarting") {
        setStatus(s);
        continue;
      }
      if (s && !s.phase) {
        if (s.version !== from) { window.location.reload(); return; }
        setStatus(s);
        setRestart(null);
        break;
      }
      goneSince ??= Date.now();
      setRestart(Date.now() - goneSince > RESTART_LIMIT ? "lost" : "waiting");
    }
    following.current = false;
  }, []);

  const refresh = useCallback(async () => {
    if (following.current) return;
    try {
      const s = await getUpdate();
      setStatus(s);
      if (s.phase) follow(s.version);             // started in another tab
    } catch { /* offline: the app says so already */ }
  }, [follow]);

  useEffect(() => {
    const first = setTimeout(refresh, 0);
    const t = setInterval(refresh, STATUS_EVERY);
    return () => { clearTimeout(first); clearInterval(t); };
  }, [refresh]);

  async function check() {
    setChecking(true);
    try { setStatus(await checkUpdate()); }
    catch { setStatus(s => ({ ...s, error: OFFLINE })); }
    finally { setChecking(false); }
  }

  async function install() {
    try {
      const s = await installUpdate();
      setStatus(s);
      if (s.phase) follow(s.version);
    } catch { setStatus(s => ({ ...s, error: OFFLINE })); }
  }

  async function setAuto(auto) {
    try { setStatus(await saveUpdateAuto(auto)); }
    catch { setStatus(s => ({ ...s, error: OFFLINE })); }
  }

  return { status, checking, restart, check, install, setAuto };
}
