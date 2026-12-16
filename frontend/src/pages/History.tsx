import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api";
// Temporarily disabled: retain CorrectionRequest.tsx for re-enabling later.
// import CorrectionRequest from "./CorrectionRequest";

const t = (iso?: string) =>
  iso ? new Intl.DateTimeFormat("en-NG", { hour: "numeric", minute: "2-digit", timeZone: "Africa/Lagos" }).format(new Date(iso)) : "—";
const displayMonth = (value: string) => new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric" }).format(new Date(`${value}-01T00:00:00`));
const openNativePicker = (button: HTMLButtonElement) => {
  const input = button.parentElement?.querySelector("input") as (HTMLInputElement & { showPicker?: () => void }) | null;
  if (!input) return;
  if (input.showPicker) input.showPicker();
  else { input.focus(); input.click(); }
};
type HistoryResponse = { records: any[]; summary: { days_present: number | null; days_absent: number | null }; not_applicable?: boolean };

export default function History() {
  const [month, setMonth] = useState(new Date().toISOString().slice(0, 7));
  // Temporarily disabled: staff correction requests from History.
  // const [selectedRecord, setSelectedRecord] = useState<number | null>(null);
  const { data, isLoading } = useQuery({
    queryKey: ["history", month],
    queryFn: () => api.get("/attendance/history/", { params: { month } }).then((r) => r.data as HistoryResponse),
  });
  const records = data?.records ?? [];
  const late = records.filter((r) => r.check_in_status === "late").length;
  const onTime = records.filter((r) => r.check_in_status === "on_time").length;

  return (
    <div className="page">
      <h2>Attendance history</h2>
      <div className="date-picker-shell history-month-picker">
        <button type="button" className="date-picker-display" onClick={(e) => openNativePicker(e.currentTarget)}>{displayMonth(month)}</button>
        <input aria-label="Attendance month" type="month" value={month} onChange={(e) => setMonth(e.target.value)} />
      </div>
      <div className="card history-summary">
        <div><small>Days present</small><b>{data?.not_applicable ? "N/A" : data?.summary.days_present ?? 0}</b></div>
        <div><small>Days absent</small><b>{data?.not_applicable ? "N/A" : data?.summary.days_absent ?? 0}</b></div>
        <div><small>On time</small><b>{data?.not_applicable ? "N/A" : onTime}</b></div>
        <div><small>Late</small><b>{data?.not_applicable ? "N/A" : late}</b></div>
      </div>
      {isLoading && <p className="muted">Loading…</p>}
      {!isLoading && records.length === 0 && <p className="muted">No attendance records for this month.</p>}
      {records.map((r) => (
        <div className="row-card" key={r.id}>
          <div>
            <b>{new Date(r.date).toLocaleDateString("en-NG", { weekday: "short", day: "numeric", month: "short" })}</b>
            <small>{t(r.check_in_at)} → {t(r.check_out_at)} · {r.activity_count} activities</small>
          </div>
          <div><span className={`pill ${data?.not_applicable ? "not-applicable" : r.check_in_status}`}>{data?.not_applicable ? "N/A" : r.check_in_status === "late" ? "LATE" : "ON TIME"}</span>{/* Temporarily disabled: <button className="btn correction-btn" onClick={() => setSelectedRecord(r.id)}>Request correction</button> */}</div>
        </div>
      ))}
      {/* Temporarily disabled: correction-request modal. */}
    </div>
  );
}
