import { useEffect, useRef, useState } from "react";
import { api, errorOf } from "../api";
import { deviceLabel, deviceToken } from "../lib/device";
import type { Fix } from "../lib/geo";

type Props = { mode: "enrol" | "verify"; action?: "check-in" | "check-out"; onComplete: (verificationId?: string, location?: Fix) => void | Promise<void>; onClose: () => void };
const ENROL_STEPS = ["Look straight at the camera"];
type FaceBox = { boundingBox: { width: number; height: number } };
type BrowserFaceDetector = { detect: (source: HTMLVideoElement) => Promise<FaceBox[]> };
type BrowserFaceDetectorConstructor = new () => BrowserFaceDetector;

function brightenDarkCapture(canvas: HTMLCanvasElement) {
  const context = canvas.getContext("2d");
  if (!context) return;
  const frame = context.getImageData(0, 0, canvas.width, canvas.height);
  let luminance = 0;
  for (let index = 0; index < frame.data.length; index += 4) luminance += (0.2126 * frame.data[index]) + (0.7152 * frame.data[index + 1]) + (0.0722 * frame.data[index + 2]);
  const average = luminance / (frame.data.length / 4);
  // Keep normal captures untouched. A mild gamma lift helps faces which are
  // underexposed because of a bright window or light behind the staff member.
  if (average >= 110) return;
  const gamma = Math.max(0.58, Math.min(0.9, Math.log(140 / 255) / Math.log(Math.max(average, 20) / 255)));
  for (let index = 0; index < frame.data.length; index += 4) {
    for (let channel = 0; channel < 3; channel += 1) {
      const lifted = 255 * Math.pow(frame.data[index + channel] / 255, gamma);
      frame.data[index + channel] = Math.max(0, Math.min(255, ((lifted - 128) * 1.06) + 128));
    }
  }
  context.putImageData(frame, 0, 0);
}

export default function FaceCapture({ mode, action, onComplete, onClose }: Props) {
  const video = useRef<HTMLVideoElement>(null); const stream = useRef<MediaStream | null>(null);
  const [steps, setSteps] = useState<string[]>(mode === "enrol" ? ENROL_STEPS : []);
  const [challengeId, setChallengeId] = useState(""); const [images, setImages] = useState<string[]>([]);
  const [error, setError] = useState(""); const [busy, setBusy] = useState(true);
  const [guidance, setGuidance] = useState("Preparing camera…");
  const [location, setLocation] = useState<Fix | null>(null); const [locationMessage, setLocationMessage] = useState("Finding GPS accuracy…");
  const close = () => { stream.current?.getTracks().forEach((track) => track.stop()); onClose(); };
  useEffect(() => { let mounted = true; let guidanceTimer: number | undefined; let locationWatch: number | undefined;
    (async () => { try {
      if (!window.isSecureContext) {
        throw new Error("Face verification requires a secure HTTPS connection. Open the official attendance website using https:// and try again.");
      }
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Your current browser cannot access the camera for face verification. Open the attendance website directly in the latest Chrome, Safari, Edge, or Firefox browser, then allow camera access.");
      }
      const camera = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: "user" }, width: { ideal: 540 }, height: { ideal: 540 } }, audio: false });
      if (!mounted) { camera.getTracks().forEach((track) => track.stop()); return; }
      stream.current = camera; if (video.current) { video.current.srcObject = camera; await video.current.play(); }
      if (mode === "verify" && navigator.geolocation) {
        locationWatch = navigator.geolocation.watchPosition(
          (position) => { if (!mounted) return; const fix = { latitude: position.coords.latitude, longitude: position.coords.longitude, accuracy: position.coords.accuracy }; setLocation(fix); setLocationMessage(`${Math.round(fix.accuracy)} m accuracy`); },
          () => { if (mounted) setLocationMessage("GPS accuracy unavailable"); },
          { enableHighAccuracy: true, maximumAge: 0, timeout: 15000 },
        );
      } else if (mode === "verify") setLocationMessage("GPS is unavailable on this device");
      const Detector = (window as unknown as { FaceDetector?: BrowserFaceDetectorConstructor }).FaceDetector;
      const detector = Detector ? new Detector() : undefined;
      const inspectFrame = async () => {
        const liveVideo = video.current;
        if (!mounted || !liveVideo?.videoWidth) return;
        const sample = document.createElement("canvas"); const side = 120;
        sample.width = side; sample.height = Math.max(1, Math.round(liveVideo.videoHeight * (side / liveVideo.videoWidth)));
        const sampleContext = sample.getContext("2d");
        sampleContext?.drawImage(liveVideo, 0, 0, sample.width, sample.height);
        const pixels = sampleContext?.getImageData(0, 0, sample.width, sample.height).data;
        if (!pixels) return;
        let total = 0; let totalSquared = 0; const count = pixels.length / 4;
        for (let index = 0; index < pixels.length; index += 4) { const light = (0.2126 * pixels[index]) + (0.7152 * pixels[index + 1]) + (0.0722 * pixels[index + 2]); total += light; totalSquared += light * light; }
        const brightness = total / count; const contrast = Math.sqrt(Math.max(0, (totalSquared / count) - (brightness * brightness)));
        if (brightness < 72) { setGuidance("More light on your face"); return; }
        if (contrast < 18) { setGuidance("Hold still"); return; }
        if (detector) {
          try {
            const faces = await detector.detect(liveVideo);
            const face = faces[0];
            if (!face || face.boundingBox.width * face.boundingBox.height < liveVideo.videoWidth * liveVideo.videoHeight * 0.11) { setGuidance("Move closer"); return; }
          } catch { /* Guidance remains useful when browser face detection is unavailable. */ }
        }
        setGuidance("Look directly at the camera");
      };
      await inspectFrame(); guidanceTimer = window.setInterval(() => { void inspectFrame(); }, 700);
      if (mode === "verify") { const { data } = await api.post("/attendance/face/challenge/", { action }); if (!mounted) return; setSteps(data.steps); setChallengeId(data.challenge_id); }
    } catch (e) {
      const cameraDenied = e instanceof DOMException && (e.name === "NotAllowedError" || e.name === "SecurityError");
      const cameraUnavailable = e instanceof DOMException && (e.name === "NotFoundError" || e.name === "OverconstrainedError");
      setError(cameraDenied ? "Camera permission is required for face verification. Allow camera access in your browser settings, then try again." : cameraUnavailable ? "No usable front camera was found. Check that your camera is available and not being used by another app." : errorOf(e).message);
    }
    finally { if (mounted) setBusy(false); } })();
    return () => { mounted = false; if (guidanceTimer) window.clearInterval(guidanceTimer); if (locationWatch !== undefined) navigator.geolocation?.clearWatch(locationWatch); stream.current?.getTracks().forEach((track) => track.stop()); };
  }, [action, mode]);
  const capture = async () => {
    if (!video.current || !video.current.videoWidth) return setError("Camera is still starting. Please wait.");
    // Keep all facial detail the server can use (its inference cap is 480px).
    // The previous 400px / 0.76 JPEG capture could blur facial features on
    // backlit phone cameras even where the live preview looked clear.
    const maxDimension = 480;
    const scale = Math.min(1, maxDimension / Math.max(video.current.videoWidth, video.current.videoHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(video.current.videoWidth * scale));
    canvas.height = Math.max(1, Math.round(video.current.videoHeight * scale));
    canvas.getContext("2d")?.drawImage(video.current, 0, 0, canvas.width, canvas.height);
    brightenDarkCapture(canvas);
    const next = [...images, canvas.toDataURL("image/jpeg", 0.88)]; setImages(next); setError("");
    if (next.length < 1) return;
    setBusy(true);
    try {
      if (mode === "enrol") await api.post("/staff/face/enroll/", { images: next, device_token: deviceToken(), label: deviceLabel() });
      else { const { data } = await api.post("/attendance/face/verify/", { challenge_id: challengeId, images: next }); close(); onComplete(data.verification_id, location ?? undefined); return; }
      close(); await onComplete();
    } catch (e) { setImages([]); setError(errorOf(e).message); }
    finally { setBusy(false); }
  };
  // The server challenge currently requires a straight-on capture. Keep its
  // readiness gate, but show the more useful live camera guidance to staff.
  const step = guidance;
  return <div className="sheet-backdrop" role="presentation"><div className="sheet face-sheet" role="dialog" aria-modal="true" aria-labelledby="face-title">
    <div className="grab" /><h3 id="face-title">{mode === "enrol" ? "Set up face verification" : "Verify your face"}</h3>
    <p className="muted">{mode === "enrol" ? "Your camera capture is used only to create an encrypted facial template. Photos are not retained." : "Look straight at the camera. Do not use a photograph, video, or another screen."}</p>
    <div className="face-preview"><video ref={video} muted playsInline /></div>
    <p className="face-step"><b>Live camera check:</b> {step}</p>
    {mode === "verify" && <p className={`face-gps ${location && location.accuracy <= 20 ? "good" : ""}`}><span aria-hidden="true"></span><b>GPS accuracy:</b> {locationMessage}</p>}
    {error && <div className="alert error">{error}</div>}
    <div className="row"><button className="btn" disabled={busy} onClick={close}>Cancel</button><button className="btn primary" disabled={busy || !steps.length} onClick={capture}>{busy ? "Preparing…" : "Capture and verify"}</button></div>
  </div></div>;
}
