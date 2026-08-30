import { useEffect, useRef, useState } from "react";
import { socket } from "../ws";

// Visibility INTO — and now action ON — the approval store.
//
// Approve/deny still resolve through the exact same voice-gate path a spoken or
// typed confirmation takes: the buttons replay the approval's own confirm/cancel
// phrase over the existing /ws channel (socket.sendCommand → {message: "<phrase>"}).
// The server's pending-action gate matches that phrase, resolves the store row,
// AND runs the kind's executor (sends the message / re-runs the risky action).
// So this panel adds NO new write endpoint and duplicates NO gate logic — it just
// says, on your behalf, the words you would otherwise have to say out loud.

type Approval = {
  id: number;
  kind: string;
  summary: string;
  details?: { to?: string | null; body?: string | null };
  confirm_phrase: string;
  cancel_phrase: string;
  ttl_seconds: number;
  turns_left: number;
};

const URGENT_SECONDS = 10; // amber + pulse under this much wall-clock TTL

function fmtTtl(s: number): string {
  if (s <= 0) return "expired";
  if (s < 60) return `${Math.round(s)}s`;
  const m = Math.floor(s / 60);
  const r = Math.round(s % 60);
  return `${m}m ${r}s`;
}

export function ApprovalsPanel() {
  const [items, setItems] = useState<Approval[]>([]);
  const [err, setErr] = useState(false);
  // Ids whose approve/deny phrase we've already sent, awaiting the poll to drop
  // them. Keeps the buttons from double-firing an irreversible action and gives
  // instant feedback before the ~2s reconcile.
  const [acting, setActing] = useState<Record<number, "approve" | "deny">>({});
  const actingRef = useRef(acting);
  actingRef.current = acting;

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const r = await fetch("/api/approvals");
        if (!r.ok) throw new Error();
        const d = await r.json();
        if (!alive) return;
        const next: Approval[] = Array.isArray(d.pending) ? d.pending : [];
        setItems(next);
        setErr(false);
        // Drop any acting flag whose row the store has since resolved (it's gone
        // from the feed), so ids can't leak as the row count changes.
        const live = new Set(next.map((a) => a.id));
        const stale = Object.keys(actingRef.current).some((id) => !live.has(Number(id)));
        if (stale) {
          setActing((prev) => {
            const kept: Record<number, "approve" | "deny"> = {};
            for (const [id, v] of Object.entries(prev)) {
              if (live.has(Number(id))) kept[Number(id)] = v;
            }
            return kept;
          });
        }
      } catch {
        if (alive) setErr(true);
      }
    };
    load();
    const iv = window.setInterval(load, 2000);
    return () => {
      alive = false;
      window.clearInterval(iv);
    };
  }, []);

  const act = (a: Approval, kind: "approve" | "deny") => {
    const phrase = kind === "approve" ? a.confirm_phrase : a.cancel_phrase;
    if (!phrase || acting[a.id]) return;
    setActing((prev) => ({ ...prev, [a.id]: kind }));
    socket.sendCommand(phrase);
  };

  return (
    <div className="panel approvals">
      <div className="panel-title">
        PENDING APPROVALS {items.length > 0 && <span className="badge">{items.length}</span>}
      </div>
      {err && <div className="panel-dim">approval store unavailable</div>}
      {!err && items.length === 0 && <div className="panel-dim">Nothing awaiting confirmation.</div>}
      {items.map((a) => {
        const urgent = a.ttl_seconds > 0 && a.ttl_seconds <= URGENT_SECONDS;
        const state = acting[a.id];
        const hasDetails = a.details && (a.details.to || a.details.body);
        return (
          <div key={a.id} className={`approval-card${state ? " acting" : ""}`}>
            <div className="approval-kind">{a.kind}</div>

            {hasDetails ? (
              <div className="approval-detail">
                {a.details?.to && (
                  <div className="approval-to">
                    TO <b>{a.details.to}</b>
                  </div>
                )}
                {a.details?.body && <div className="approval-body">{a.details.body}</div>}
              </div>
            ) : (
              a.summary && <div className="approval-summary">{a.summary}</div>
            )}

            <div className="approval-meta">
              <span className={`approval-ttl${urgent ? " urgent" : ""}`}>
                ⏳ {fmtTtl(a.ttl_seconds)}
              </span>
              {a.turns_left > 0 && (
                <span className="approval-turns" title="expires after this many unrelated turns">
                  ⟳ {a.turns_left} {a.turns_left === 1 ? "turn" : "turns"}
                </span>
              )}
            </div>

            {state ? (
              <div className="approval-acting-note">
                {state === "approve" ? "Approving…" : "Cancelling…"}
              </div>
            ) : (
              <div className="approval-actions">
                {a.confirm_phrase && (
                  <button
                    className="approval-btn approve"
                    onClick={() => act(a, "approve")}
                    title={`says: "${a.confirm_phrase}"`}
                  >
                    ✓ Approve
                  </button>
                )}
                {a.cancel_phrase && (
                  <button
                    className="approval-btn deny"
                    onClick={() => act(a, "deny")}
                    title={`says: "${a.cancel_phrase}"`}
                  >
                    ✕ Deny
                  </button>
                )}
              </div>
            )}
          </div>
        );
      })}
    </div>
  );
}
