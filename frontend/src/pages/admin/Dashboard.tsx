import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../../api";

const CARDS: [string, string, string][] = [
  ["total_staff", "Total staff", "neutral"], ["on_time", "On time", "success"], ["late", "Late", "danger"], ["absent", "Absent", "warning"],
  ["on_site", "On-site now", "primary"], ["checked_out", "Checked out", "neutral"], ["official_duty", "Official duty", "primary"],
  ["on_leave", "On leave", "neutral"],
];
const time = (iso?: string) =>
  iso ? new Intl.DateTimeFormat("en-NG", { hour: "numeric", minute: "2-digit", timeZone: "Africa/Lagos" }).format(new Date(iso)) : "—";
const today = new Intl.DateTimeFormat("en-NG", { weekday: "long", day: "numeric", month: "long", year: "numeric", timeZone: "Africa/Lagos" }).format(new Date());

export default function AdminDashboard() {
  const [livePage, setLivePage] = useState(1);
  const [query, setQuery] = useState(""); const [campus, setCampus] = useState(""); const [department, setDepartment] = useState("");
  const stats = useQuery({ queryKey: ["dash"], queryFn: () => api.get("/admin/dashboard/").then((r) => r.data), refetchInterval: 15_000 });
  const filters = useQuery({ queryKey: ["live-filters"], queryFn: () => api.get("/admin/attendance/filters/").then((r) => r.data as { campuses: { id: number; name: string }[]; departments: { id: number; name: string; campus_ids: number[] }[] }) });
  const live = useQuery({
    queryKey: ["live", livePage, query, campus, department],
    queryFn: () => api.get("/admin/attendance/", { params: { page: livePage, q: query, campus, department } }).then((r) => r.data as { count: number; page: number; page_size: number; results: any[] }),
    refetchInterval: 15_000,
  });
  const totalLivePages = Math.max(1, Math.ceil((live.data?.count ?? 0) / (live.data?.page_size ?? 50)));
  const visibleDepartments = campus ? filters.data?.departments.filter((item) => item.campus_ids.includes(Number(campus))) : filters.data?.departments;

  return (
    <div className="page wide dashboard-page">
      <section className="dashboard-hero">
        <div>
          <p className="dashboard-eyebrow">Attendance overview</p>
          <h2>Today’s attendance</h2>
          <p>{today}</p>
        </div>
        <div className="dashboard-refresh" aria-label="Live data refreshes automatically"><span></span> Live</div>
      </section>
      {stats.data?.non_working_reason && <div className="alert success">Office closed today. {stats.data.non_working_reason} No staff are counted as absent.</div>}
      <div className="stats dashboard-stats">
        {CARDS.map(([k, label, tone]) => (
          <div className={`stat dashboard-stat ${tone}`} key={k}>
            <small>{label}</small><b>{stats.data?.[k] ?? "…"}</b>
          </div>
        ))}
      </div>
      <section className="dashboard-live-card">
        <div className="dashboard-live-sticky-head">
          <div className="dashboard-live-heading">
            <div><h3>Live board</h3><p>Attendance recorded today across your permitted staff.</p></div>
            <span className="dashboard-record-count">{live.data?.count ?? 0} records</span>
          </div>
          <div className="dashboard-live-filters" aria-label="Filter live attendance">
            <input value={query} placeholder="Search staff name or IPPIS…" onChange={(e) => { setQuery(e.target.value); setLivePage(1); }} />
            <select value={campus} onChange={(e) => { setCampus(e.target.value); setDepartment(""); setLivePage(1); }}><option value="">All campuses</option>{filters.data?.campuses.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
            <select value={department} onChange={(e) => { setDepartment(e.target.value); setLivePage(1); }}><option value="">All departments</option>{visibleDepartments?.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select>
            {(query || campus || department) && <button className="link" onClick={() => { setQuery(""); setCampus(""); setDepartment(""); setLivePage(1); }}>Clear</button>}
          </div>
        </div>
        <div className="table-wrap dashboard-table-wrap">
          <table>
            <thead><tr><th>Staff</th><th>Department</th><th>In</th><th>Out</th><th>Status</th><th>Campus</th><th></th></tr></thead>
            <tbody>
              {live.data?.results.map((r) => (
                <tr key={r.id}>
                  <td><strong>{r.name}</strong><small>{r.ippis}</small></td><td>{r.department || "—"}</td>
                  <td>{time(r.check_in_at)}</td><td>{time(r.check_out_at)}</td>
                  <td><span className={`dashboard-status ${r.status === "late" ? "late" : "on-time"}`}>{r.status === "late" ? "Late" : "On time"}</span></td><td>{r.campus}</td>
                  <td>{r.review === "review_required" && <span className="pill review">REVIEW REQUIRED</span>}</td>
                </tr>
              ))}
              {!live.isLoading && !live.data?.results.length && <tr><td className="dashboard-empty" colSpan={7}>No attendance has been recorded today.</td></tr>}
            </tbody>
          </table>
        </div>
        {(live.data?.count ?? 0) > 0 && <div className="staff-pagination dashboard-pagination" aria-label="Live board pagination">
          <small>{live.data?.count} attendance records · Page {livePage} of {totalLivePages}</small>
          <div>
            <button className="btn" disabled={livePage === 1} onClick={() => setLivePage((page) => page - 1)}>Previous</button>
            <button className="btn" disabled={livePage >= totalLivePages} onClick={() => setLivePage((page) => page + 1)}>Next</button>
          </div>
        </div>}
      </section>
    </div>
  );
}
