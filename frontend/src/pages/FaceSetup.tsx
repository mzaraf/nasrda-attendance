import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { api, errorOf } from "../api";
import { useAuth } from "../auth";
import FaceCapture from "../components/FaceCapture";

type Status = { status: "not_enrolled" | "active" | "revoked"; enrolled_at: string | null; last_verified_at: string | null };
type Device = { id: number; label: string; status: "pending" | "active" | "revoked"; registered_at: string; last_seen_at: string | null; removal_pending: boolean };
const date = (value: string | null) => value ? new Intl.DateTimeFormat("en-NG", { dateStyle: "medium", timeStyle: "short", timeZone: "Africa/Lagos" }).format(new Date(value)) : "—";

export default function FaceSetup() {
  const { refresh } = useAuth(); const qc = useQueryClient(); const [enrolling, setEnrolling] = useState(false); const [removing, setRemoving] = useState<number | null>(null); const [removalOpen, setRemovalOpen] = useState(false); const [removalReason, setRemovalReason] = useState(""); const [removalError, setRemovalError] = useState("");
  const { data, isLoading, refetch: refetchFace } = useQuery({ queryKey: ["face-status"], queryFn: () => api.get("/staff/face/").then((r) => r.data as Status) });
  const { data: devices = [], refetch: refetchDevices } = useQuery({ queryKey: ["device-bindings"], queryFn: () => api.get("/staff/devices/").then((r) => r.data as Device[]) });
  if (isLoading) return <div className="page"><p className="muted">Loading…</p></div>;
  const active = data?.status === "active";
  const activeDevice = devices.find((device) => device.status === "active");
  const canBindReplacement = active && !activeDevice;
  const requestRemoval = async () => {
    if (!activeDevice) return;
    setRemoving(activeDevice.id); setRemovalError("");
    try {
      await api.post(`/staff/devices/${activeDevice.id}/remove-request/`, { reason: removalReason.trim() });
      qc.invalidateQueries({ queryKey: ["device-bindings"] });
      setRemovalOpen(false); setRemovalReason("");
    } catch (e) { setRemovalError(errorOf(e).message); }
    finally {
      setRemoving(null);
    }
  };
  return <div className="page"><h2>Face verification</h2>
    <div className="card">{active ? <><b>✓ Face verification is active</b><p className="muted">Enrolled {date(data?.enrolled_at)} · last verified {date(data?.last_verified_at)}</p>{activeDevice?.removal_pending ? <p className="status-rejected">Device removal is awaiting administrator approval.</p> : activeDevice ? <button className="btn" disabled={removing === activeDevice.id} onClick={() => { setRemovalError(""); setRemovalOpen(true); }}>Remove device</button> : canBindReplacement && <button className="btn primary" onClick={() => setEnrolling(true)}>Set up device</button>}</> : <><h3>Set up face verification</h3><p className="muted">Use the front camera in good lighting. This also registers this browser/device automatically.</p><button className="btn primary" onClick={() => setEnrolling(true)}>Start face setup</button></>}</div>
    {enrolling && <FaceCapture mode="enrol" onClose={() => setEnrolling(false)} onComplete={async () => { setEnrolling(false); await Promise.all([refetchFace(), refetchDevices()]); refresh(); }} />}
    {removalOpen && <div className="sheet-backdrop"><div className="sheet" role="dialog" aria-modal="true" aria-labelledby="remove-device-title" style={{ maxWidth: 480, margin: "0 auto" }}><div className="grab" /><h3 id="remove-device-title">Remove device</h3><p className="muted">You may tell the administrator why this device should be removed. Your device and Face ID remain active until the request is approved.</p><label>Reason <span className="muted">(optional)</span></label><textarea autoFocus value={removalReason} maxLength={500} placeholder="e.g. Changed device, lost device, or device no longer works" onChange={(e) => setRemovalReason(e.target.value)} /><small className="muted">{removalReason.length}/500 characters</small>{removalError && <div className="alert error">{removalError}</div>}<div className="row"><button className="btn" disabled={removing !== null} onClick={() => { setRemovalOpen(false); setRemovalReason(""); setRemovalError(""); }}>Cancel</button><button className="btn primary" disabled={removing !== null} onClick={requestRemoval}>{removing ? "Submitting…" : "Submit request"}</button></div></div></div>}
  </div>;
}
