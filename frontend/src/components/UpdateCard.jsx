import Icon from "./Icon";
import { fmtAgo, plural } from "../lib/fmt";
import { useJobs } from "../lib/jobs";

/* Settings → About → Updates: is there a newer release, and the button that
   installs it (lib/updates.js). ``unsaved``: the Settings cards with edits a
   restart would lose, by name. */
export default function UpdateCard({ updates, unsaved = [] }) {
  const { status: s, checking, check, install, setAuto } = updates;
  const { active } = useJobs();
  const busy = !!s?.phase;

  return (
    <div className="card" id="updates">
      <div className="card-title">Updates</div>
      {!s ? <p className="page-lede">Loading…</p> : (
        <>
          <div className="update-row">
            <div>
              <div className="update-version">FeedVlt {s.version}</div>
              {!s.from_source && (
                <div className="update-hint">
                  {s.checked_at ? `Checked ${fmtAgo(s.checked_at)}` : "Never checked"}
                  {s.checked_at && !s.available && !s.error && (s.latest ? " · you have the newest version" : " · no release out yet")}
                </div>
              )}
            </div>
            {!s.from_source && (
              <button type="button" className="btn-secondary" onClick={check} disabled={checking || busy}>
                <Icon name="refresh" size={14} className={checking ? "spin" : ""} />{checking ? "Checking…" : "Check now"}
              </button>
            )}
          </div>

          {s.available && (
            <div className="update-new">
              <div className="update-row">
                <div>
                  <b>FeedVlt {s.latest} is out</b>
                  {s.notes_url && (
                    <a className="update-notes" href={s.notes_url} target="_blank" rel="noopener noreferrer">
                      What&rsquo;s new<Icon name="external" size={12} />
                    </a>
                  )}
                </div>
                {!s.blocked && (
                  <button type="button" className="btn-primary" onClick={install} disabled={busy || checking || unsaved.length > 0}>
                    {busy ? "Updating…" : "Update and restart"}
                  </button>
                )}
              </div>
              {busy ? (
                <>
                  <progress className="update-progress" value={s.phase === "downloading" ? s.progress : 1} max="1" aria-label="Download" />
                  <div className="update-hint" role="status">
                    {s.phase === "downloading" ? `Downloading… ${Math.round(s.progress * 100)}%`
                      : s.phase === "verifying" ? "Checking the download…" : "Restarting…"}
                  </div>
                </>
              ) : !s.blocked && (
                <div className="update-hint">
                  {unsaved.length > 0
                    ? `Not saved: ${unsaved.join(", ")}. Save or undo that first: the restart would lose it.`
                    : <>FeedVlt closes, updates itself and starts again, and this page reloads. Your library and
                        settings stay as they are. {active > 0
                          ? `${plural(active, "job")} not finished yet will be stopped, as when you quit.`
                          : "A sync still running then is stopped, as when you quit."}</>}
                </div>
              )}
            </div>
          )}

          {s.blocked && (s.available || s.from_source) && <p className="update-hint update-blocked">{s.blocked}</p>}
          {s.error && !busy && <div className="msg err" role="alert">{s.error}</div>}

          {!s.from_source && (
            <>
              <label className="dl-toggle update-auto">
                <input type="checkbox" checked={!!s.auto} onChange={e => setAuto(e.target.checked)} />
                <span>Check for a new version once a day</span>
              </label>
              <div className="update-hint">
                It asks GitHub which release is the newest and only tells you. Nothing installs until you say so.
              </div>
            </>
          )}
        </>
      )}
    </div>
  );
}
