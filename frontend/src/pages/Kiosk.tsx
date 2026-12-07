import { useEffect, useRef, useState } from "react";
import { api, errorOf } from "../api";
import { deviceToken } from "../lib/device";

type KioskInfo = { label: string; department: string; campus: string };
type KioskAvailability = { check_in: { available: boolean; message: string }; check_out: { available: boolean; message: string } };

function location(): Promise<{ latitude: number; longitude: number; accuracy: number }> {
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) {
      reject(new Error("This browser does not support location services."));
      return;
    }
    navigator.geolocation.getCurrentPosition(
      (p) => resolve({ latitude: p.coords.latitude, longitude: p.coords.longitude, accuracy: p.coords.accuracy }),
      () => reject(new Error("Location is required to record attendance. Enable location for this kiosk and try again.")),
      { enableHighAccuracy: true, timeout: 15000, maximumAge: 0 },
    );
  });
}

export default function Kiosk() {
  const video = useRef<HTMLVideoElement>(null); const stream = useRef<MediaStream | null>(null);
  const [info, setInfo] = useState<KioskInfo | null>(null); const [activation, setActivation] = useState("");
  const [ippis, setIppis] = useState(""); const [password, setPassword] = useState(""); const [mode, setMode] = useState<"attendance" | "enrol">("attendance");
  const [action, setAction] = useState<"check-in" | "check-out">("check-in"); const [message, setMessage] = useState(""); const [busy, setBusy] = useState(false); const [cameraReady, setCameraReady] = useState(false); const [availability, setAvailability] = useState<KioskAvailability | null>(null);
  const stopCamera = () => { stream.current?.getTracks().forEach((track) => track.stop()); stream.current = null; setCameraReady(false); };
  const reset = () => { setIppis(""); setPassword(""); setAvailability(null); stopCamera(); };
  const load = async () => {
    try { const { data } = await api.post("/kiosk/status/", { device_token: deviceToken() }); setInfo(data); }
    catch { setInfo(null); }
  };
  useEffect(() => { load(); return stopCamera; }, []);
  useEffect(() => {
    if (!info || !ippis.trim()) { setAvailability(null); return; }
    let active = true;
    const timer = window.setTimeout(async () => {
      try {
        const { data } = await api.post("/kiosk/availability/", { device_token: deviceToken(), ippis_number: ippis.trim() });
        if (active) setAvailability(data);
      } catch { if (active) setAvailability(null); }
    }, 300);
    return () => { active = false; window.clearTimeout(timer); };
  }, [ippis, info]);
  const activate = async () => { setBusy(true); setMessage(""); try { const { data } = await api.post("/kiosk/activate/", { activation_code: activation, device_token: deviceToken() }); setInfo(data); setActivation(""); } catch (e) { setMessage(errorOf(e).message); } finally { setBusy(false); } };
  const startCamera = async () => {
    setMessage(""); try {
      if (!window.isSecureContext) throw new Error("Camera access requires the official HTTPS attendance website.");
      const camera = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "user" }, width: { ideal: 720 }, height: { ideal: 720 } }, audio: false });
      stream.current = camera; if (video.current) { video.current.srcObject = camera; await video.current.play(); } setCameraReady(true);
    } catch (e) { setMessage(errorOf(e).message || "Allow camera access for this kiosk and try again."); }
  };
  const image = () => {
    if (!video.current?.videoWidth) throw new Error("Camera is still starting. Please wait.");
    const canvas = document.createElement("canvas"); const max = 540; const scale = Math.min(1, max / Math.max(video.current.videoWidth, video.current.videoHeight));
    canvas.width = Math.round(video.current.videoWidth * scale); canvas.height = Math.round(video.current.videoHeight * scale);
    canvas.getContext("2d")?.drawImage(video.current, 0, 0, canvas.width, canvas.height); return canvas.toDataURL("image/jpeg", .82);
  };
  const submit = async () => {
    if (!ippis.trim()) return setMessage("Enter the staff IPPIS number.");
    const windowStatus = action === "check-in" ? availability?.check_in : availability?.check_out;
    if (mode === "attendance" && windowStatus && !windowStatus.available) return setMessage(windowStatus.message);
    if (!cameraReady) return setMessage("Start the camera before continuing.");
    setBusy(true); setMessage("");
    try {
      const images = [image()];
      if (mode === "enrol") {
        if (!password) throw new Error("Enter the staff password to register a face profile.");
        const { data } = await api.post("/kiosk/enroll/", { device_token: deviceToken(), ippis_number: ippis.trim(), password, images });
        setMessage(data.message || "Face profile registered successfully. You may now use this kiosk to check in or check out.");
      } else {
        const geo = await location();
        const { data } = await api.post("/kiosk/attendance/", { device_token: deviceToken(), ippis_number: ippis.trim(), action, images, ...geo });
        setMessage(action === "check-in" ? `Check-in recorded at ${new Date(data.check_in_at).toLocaleTimeString()}.` : `Check-out recorded at ${new Date(data.check_out_at).toLocaleTimeString()}.`);
      }
      reset();
    } catch (e) { setMessage(e instanceof Error ? e.message : errorOf(e).message); } finally { setBusy(false); }
  };
  if (!info) return (
    <main className="kiosk kiosk-activation-page">
      <section className="kiosk-activation-card" aria-label="Department kiosk activation">
        <header className="kiosk-activation-brand">
          <img src="/logo.png" alt="NASRDA" />
          <div><p>NASRDA Staff Attendance</p><h1>Department kiosk setup</h1></div>
        </header>
        <div className="kiosk-activation-body">
          <div className="kiosk-activation-icon" aria-hidden="true">▣</div>
          <h2>Activate this kiosk</h2>
          <p>Enter the one-time activation code issued by an administrator to securely assign this device to a department and campus.</p>
          <label htmlFor="kiosk-activation-code">Activation code</label>
          <input id="kiosk-activation-code" value={activation} placeholder="Paste the activation code" onChange={(e) => setActivation(e.target.value)} autoComplete="off" spellCheck={false} />
          <button className="btn primary" disabled={busy || !activation.trim()} onClick={activate}>{busy ? "Activating kiosk…" : "Activate kiosk"}</button>
          {message && <div className="alert error">{message}</div>}
        </div>
        <footer><span aria-hidden="true">●</span> This device will be linked only after successful activation.</footer>
      </section>
    </main>
  );
  const chooseMode = (next: "attendance" | "enrol") => { reset(); setMessage(""); setMode(next); };
  const isSuccess = message.includes("recorded") || message.includes("registered") || message.includes("already registered");
  const activeWindow = action === "check-in" ? availability?.check_in : availability?.check_out;
  return (
    <main className="kiosk">
      <div className="kiosk-head">
        <img src="/logo.png" alt="NASRDA" />
        <div><p className="kiosk-eyebrow">NASRDA Staff Attendance</p><h1>{info.department} kiosk</h1><p>{info.label} <span>•</span> {info.campus}</p></div>
      </div>
      <section className="card kiosk-card" aria-label="Kiosk attendance services">
        <div className="kiosk-tabs" role="tablist" aria-label="Kiosk service">
          <button role="tab" aria-selected={mode === "attendance"} className={mode === "attendance" ? "active" : ""} onClick={() => chooseMode("attendance")}>
            <span aria-hidden="true">◷</span> Attendance
          </button>
          <button role="tab" aria-selected={mode === "enrol"} className={mode === "enrol" ? "active" : ""} onClick={() => chooseMode("enrol")}>
            <span aria-hidden="true">◉</span> Register face
          </button>
        </div>
        <div className="kiosk-panel" role="tabpanel">
          <div className="kiosk-panel-heading">
            <div><h2>{mode === "enrol" ? "Register a face profile" : "Record attendance"}</h2><p>{mode === "enrol" ? "Confirm the staff member with their IPPIS number, password, and a live capture." : "Select an action, then complete the live camera and location check."}</p></div>
            {mode === "attendance" && <div className="kiosk-action-tabs" role="tablist" aria-label="Attendance action">
              <button role="tab" aria-selected={action === "check-in"} className={action === "check-in" ? "active" : ""} disabled={!!availability && !availability.check_in.available} onClick={() => { setAction("check-in"); setMessage(""); }}>Check in</button>
              <button role="tab" aria-selected={action === "check-out"} className={action === "check-out" ? "active" : ""} disabled={!!availability && !availability.check_out.available} onClick={() => { setAction("check-out"); setMessage(""); }}>Check out</button>
            </div>}
          </div>
          <div className="kiosk-workspace">
            <div className="kiosk-form">
              <div className="kiosk-step"><span>1</span><b>Staff details</b></div>
              <label htmlFor="kiosk-ippis">IPPIS number</label>
              <input id="kiosk-ippis" value={ippis} inputMode="numeric" autoComplete="off" placeholder="Enter IPPIS number" onChange={(e) => setIppis(e.target.value)} />
              {mode === "attendance" && activeWindow && <p className={`kiosk-window ${activeWindow.available ? "open" : "closed"}`}>{activeWindow.message}</p>}
              {mode === "enrol" && <><label htmlFor="kiosk-password">Password</label><input id="kiosk-password" type="password" value={password} autoComplete="off" placeholder="Enter staff password" onChange={(e) => setPassword(e.target.value)} /></>}
              <div className="kiosk-step kiosk-step-camera"><span>2</span><b>Live verification</b></div>
              {!cameraReady ? <button className="btn kiosk-camera-button" disabled={busy || (mode === "attendance" && !!activeWindow && !activeWindow.available)} onClick={startCamera}>Open camera</button> : <button className="btn primary kiosk-submit" disabled={busy || (mode === "attendance" && !!activeWindow && !activeWindow.available)} onClick={submit}>{busy ? "Verifying…" : mode === "enrol" ? "Capture and register face" : action === "check-in" ? "Capture and check in" : "Capture and check out"}</button>}
              {message && <div className={`alert ${isSuccess ? "success" : "error"}`}>{message}</div>}
            </div>
            <aside className="kiosk-camera-wrap">
              <div className="kiosk-camera-label"><span className={cameraReady ? "kiosk-status ready" : "kiosk-status"} />{cameraReady ? "Camera ready" : "Camera required"}</div>
              <div className="face-preview kiosk-camera"><video ref={video} muted playsInline /></div>
              <p className="kiosk-camera-help">Position your face inside the frame and look directly at the camera.</p>
            </aside>
          </div>
        </div>
      </section>
    </main>
  );
}
