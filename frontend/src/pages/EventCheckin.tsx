import { useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import { api, errorOf } from "../api";

type EventInfo = { name: string; description: string; status: string; location: string; location_scope: string };

function getLocation(): Promise<{ latitude: number; longitude: number; accuracy: number }> {
  return new Promise((resolve, reject) => {
    if (!navigator.geolocation) return reject(new Error("This browser does not support location services."));
    navigator.geolocation.getCurrentPosition((position) => resolve({ latitude: position.coords.latitude, longitude: position.coords.longitude, accuracy: position.coords.accuracy }), () => reject(new Error("Location is required for event attendance. Allow location access and try again.")), { enableHighAccuracy: true, timeout: 15000, maximumAge: 0 });
  });
}

export default function EventCheckin() {
  const { token = "" } = useParams(); const video = useRef<HTMLVideoElement>(null); const stream = useRef<MediaStream | null>(null);
  const [event, setEvent] = useState<EventInfo | null>(null); const [ippis, setIppis] = useState(""); const [cameraReady, setCameraReady] = useState(false); const [busy, setBusy] = useState(false); const [message, setMessage] = useState("");
  const stopCamera = () => { stream.current?.getTracks().forEach((track) => track.stop()); stream.current = null; setCameraReady(false); };
  const load = async () => { try { const { data } = await api.get(`/events/${token}/`); setEvent(data); } catch (e) { setMessage(errorOf(e).message); } };
  useEffect(() => { void load(); const id = window.setInterval(() => void load(), 10_000); return () => { window.clearInterval(id); stopCamera(); }; }, [token]);
  const action = event?.status === "check_out_open" ? "check-out" : "check-in";
  const canRecord = event?.status === "check_in_open" || event?.status === "check_out_open";
  const openCamera = async () => { try { setMessage(""); if (!window.isSecureContext) throw new Error("Camera access requires the official HTTPS attendance website."); const source = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "user" }, width: { ideal: 960 }, height: { ideal: 720 } }, audio: false }); stream.current = source; if (video.current) { video.current.srcObject = source; await video.current.play(); } setCameraReady(true); } catch (e) { setMessage(errorOf(e).message || "Allow camera access and try again."); } };
  const capture = () => { if (!video.current?.videoWidth) throw new Error("Camera is still starting. Please wait."); const canvas = document.createElement("canvas"); const scale = Math.min(1, 640 / Math.max(video.current.videoWidth, video.current.videoHeight)); canvas.width = Math.round(video.current.videoWidth * scale); canvas.height = Math.round(video.current.videoHeight * scale); canvas.getContext("2d")?.drawImage(video.current, 0, 0, canvas.width, canvas.height); return canvas.toDataURL("image/jpeg", .82); };
  const submit = async () => { if (!ippis.trim()) return setMessage("Enter your IPPIS number."); if (!cameraReady) return setMessage("Open the camera before continuing."); setBusy(true); setMessage(""); try { const location = await getLocation(); const { data } = await api.post(`/events/${token}/`, { ippis_number: ippis.trim(), action, images: [capture()], ...location }); setMessage(data.message); setIppis(""); stopCamera(); } catch (e) { setMessage(errorOf(e).message); } finally { setBusy(false); } };
  const statusText = event?.status === "draft" ? "This event has not opened yet." : event?.status === "check_in_closed" ? "Check-in is now closed. Please wait for check-out to open." : event?.status === "completed" ? "This event has ended." : "";
  return <main className="event-checkin-page"><section className="event-checkin-card"><header><img src="/logo.png" alt="NASRDA" /><div><p>NASRDA Staff Attendance</p><h1>{event?.name || "Event attendance"}</h1><small>{event?.location && `${event.location_scope === "building" ? "Building" : "Campus area"}: ${event.location}`}</small></div></header>{event?.description && <p className="event-description-text">{event.description}</p>}<div className={`event-live-state ${canRecord ? "open" : "closed"}`}><span />{canRecord ? `${action === "check-in" ? "Check-in" : "Check-out"} is open` : statusText || "Loading event…"}</div>{canRecord && <><label>IPPIS number<input value={ippis} inputMode="numeric" autoComplete="off" placeholder="Enter IPPIS number" onChange={(e) => setIppis(e.target.value)} /></label><div className="event-camera"><video ref={video} muted playsInline />{!cameraReady && <span>Camera will appear here</span>}</div>{!cameraReady ? <button className="btn" disabled={busy} onClick={openCamera}>Open camera</button> : <button className="btn primary" disabled={busy} onClick={submit}>{busy ? "Verifying…" : `Capture and ${action}`}</button>}</>}{message && <div className={`alert ${message.includes("successfully") ? "success" : "error"}`}>{message}</div>}<p className="muted event-auto-refresh">This page updates automatically when the event organiser opens check-out.</p></section></main>;
}
