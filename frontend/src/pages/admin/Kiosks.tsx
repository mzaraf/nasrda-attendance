import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorOf } from "../../api";

type Campus = { id: number; name: string; department_ids?: number[] };
type Department = { id: number; name: string; campus_ids: number[] };
type Kiosk = { id: number; label: string; department: number; department_name: string; campus: number; campus_name: string; status: "pending" | "active" | "revoked"; activated_at: string | null; last_seen_at: string | null };
const kioskStatusLabel = (status: Kiosk["status"]) => status === "active" ? "Active" : status === "pending" ? "Pending" : "Inactive";

export default function Kiosks() {
  const qc = useQueryClient();
  const [label, setLabel] = useState(""); const [department, setDepartment] = useState(""); const [campus, setCampus] = useState(""); const [message, setMessage] = useState(""); const [activationCode, setActivationCode] = useState(""); const [copied, setCopied] = useState(false);
  const { data: kiosks = [] } = useQuery({ queryKey: ["kiosks"], queryFn: () => api.get("/admin/kiosks/").then((r) => r.data as Kiosk[]) });
  const { data: departments = [] } = useQuery({ queryKey: ["departments"], queryFn: () => api.get("/admin/departments/").then((r) => r.data as Department[]) });
  const { data: campuses = [] } = useQuery({ queryKey: ["campuses"], queryFn: () => api.get("/admin/campuses/").then((r) => r.data as Campus[]) });
  const showActivationCode = (code: string) => { setActivationCode(code); setCopied(false); };
  const create = useMutation({ mutationFn: () => api.post("/admin/kiosks/", { label, department: Number(department), campus: Number(campus) }), onSuccess: ({ data }) => { showActivationCode(data.activation_code); setLabel(""); setMessage(""); qc.invalidateQueries({ queryKey: ["kiosks"] }); }, onError: (e) => setMessage(errorOf(e).message) });
  const act = useMutation({ mutationFn: ({ id, action }: { id: number; action: string }) => api.post(`/admin/kiosks/${id}/`, { action }), onSuccess: ({ data }, variables) => { if (data?.activation_code) showActivationCode(data.activation_code); else setMessage(variables.action === "delete" ? "Kiosk deleted." : "Kiosk revoked."); qc.invalidateQueries({ queryKey: ["kiosks"] }); }, onError: (e) => setMessage(errorOf(e).message) });
  const copyActivationCode = async () => { try { await navigator.clipboard.writeText(activationCode); setCopied(true); } catch { setMessage("Copy the activation code manually from the box below."); } };
  const allowedDepartments = campus ? departments.filter((d) => d.campus_ids.includes(Number(campus))) : departments;
  return <div className="page wide admin-page kiosks-page">
    <h2>Departmental kiosks</h2>
    <div className="card"><h3>Create kiosk</h3><div className="row"><div><label>Kiosk name</label><input value={label} placeholder="e.g. Reception tablet" onChange={(e) => setLabel(e.target.value)} /></div><div><label>Campus</label><select value={campus} onChange={(e) => { setCampus(e.target.value); setDepartment(""); }}><option value="">Select campus…</option>{campuses.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}</select></div><div><label>Department</label><select value={department} onChange={(e) => setDepartment(e.target.value)}><option value="">Select department…</option>{allowedDepartments.map((x) => <option key={x.id} value={x.id}>{x.name}</option>)}</select></div></div><button className="btn primary" disabled={!label || !department || !campus || create.isPending} onClick={() => create.mutate()}>{create.isPending ? "Creating…" : "Create activation code"}</button>{message && <div className="alert error">{message}</div>}</div>
    <div className="table-wrap"><table><thead><tr><th>Kiosk</th><th>Department</th><th>Campus</th><th>Status</th><th></th></tr></thead><tbody>{kiosks.map((kiosk) => <tr key={kiosk.id}><td>{kiosk.label}</td><td>{kiosk.department_name}</td><td>{kiosk.campus_name}</td><td><span className={`kiosk-status-pill ${kiosk.status}`}>{kioskStatusLabel(kiosk.status)}</span></td><td className="row">{kiosk.status === "pending" && <button className="link" onClick={() => { if (window.confirm(`Delete unused kiosk ${kiosk.label}?`)) act.mutate({ id: kiosk.id, action: "delete" }); }}>Delete</button>}{kiosk.status !== "revoked" && <button className="link" onClick={() => act.mutate({ id: kiosk.id, action: "revoke" })}>Revoke</button>}<button className="link" onClick={() => act.mutate({ id: kiosk.id, action: "reset" })}>Reset activation</button></td></tr>)}</tbody></table></div>
    {activationCode && <div className="sheet-backdrop"><div className="sheet" role="dialog" aria-modal="true" aria-labelledby="activation-code-title"><h3 id="activation-code-title">Kiosk activation code</h3><p className="muted">Copy this one-time code, then open kiosk on the assigned tablet and enter it there. For security, it will not be shown again after you close this window.</p><input className="activation-code" value={activationCode} readOnly onFocus={(e) => e.currentTarget.select()} aria-label="Kiosk activation code" /><div className="row"><button className="btn primary" onClick={copyActivationCode}>{copied ? "Copied" : "Copy code"}</button><button className="btn" onClick={() => setActivationCode("")}>Close</button></div></div></div>}
  </div>;
}
