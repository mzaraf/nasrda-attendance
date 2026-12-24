import { useEffect, useRef, useState } from "react";
import { api, errorOf } from "../api";
import { deviceLabel, deviceToken } from "../lib/device";
import type { Fix } from "../lib/geo";

type Props = { mode: "enrol" | "verify"; action?: "check-in" | "check-out"; onComplete: (verificationId?: string, location?: Fix) => void | Promise<void>; onClose: () => void };
const ENROL_STEPS = ["Look straight at the camera"];
type FaceBox = { boundingBox: { x?: number; y?: number; width: number; height: number } };
type BrowserFaceDetector = { detect: (source: CanvasImageSource) => Promise<FaceBox[]> };
type BrowserFaceDetectorConstructor = new () => BrowserFaceDetector;
type CapturedFrame = { image: string; score: number; detectedFaces?: number };
const FRAME_COUNT = 3;

const pause = (milliseconds: number) => new Promise<void>((resolve) => window.setTimeout(resolve, milliseconds));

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

function scoreCapture(canvas: HTMLCanvasElement) {
  const sample = document.createElement("canvas");
  const side = 120;
  sample.width = side;
  sample.height = Math.max(1, Math.round(canvas.height * (side / canvas.width)));
  const context = sample.getContext("2d", { willReadFrequently: true });
  if (!context) return 0;
  context.drawImage(canvas, 0, 0, sample.width, sample.height);
  const pixels = context.getImageData(0, 0, sample.width, sample.height).data;
  const greys = new Uint8Array(sample.width * sample.height);
  let brightness = 0;
  let edgeTotal = 0;
  for (let pixel = 0, index = 0; pixel < pixels.length; pixel += 4, index += 1) {
    const light = Math.round((0.2126 * pixels[pixel]) + (0.7152 * pixels[pixel + 1]) + (0.0722 * pixels[pixel + 2]));
    greys[index] = light;
    brightness += light;
    if (index % sample.width) edgeTotal += Math.abs(light - greys[index - 1]);
    if (index >= sample.width) edgeTotal += Math.abs(light - greys[index - sample.width]);
  }
  const averageBrightness = brightness / greys.length;
  // Favour normally exposed, sharp frames. This does not perform identity or
  // liveness checks; those remain server-side.
  const exposure = Math.max(0, 55 - (Math.abs(145 - averageBrightness) * 0.42));
  const sharpness = Math.min(55, (edgeTotal / greys.length) * 3.2);
  return exposure + sharpness;
}

async function captureBestFrame(liveVideo: HTMLVideoElement) {
  const Detector = (window as unknown as { FaceDetector?: BrowserFaceDetectorConstructor }).FaceDetector;
  const detector = Detector ? new Detector() : undefined;
  const frames: CapturedFrame[] = [];
  const maxDimension = 480;

  for (let index = 0; index < FRAME_COUNT; index += 1) {
    const scale = Math.min(1, maxDimension / Math.max(liveVideo.videoWidth, liveVideo.videoHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.max(1, Math.round(liveVideo.videoWidth * scale));
    canvas.height = Math.max(1, Math.round(liveVideo.videoHeight * scale));
    canvas.getContext("2d")?.drawImage(liveVideo, 0, 0, canvas.width, canvas.height);
    brightenDarkCapture(canvas);
    let detectedFaces: number | undefined;
    let framingScore = 0;
    if (detector) {
      try {
        const faces = await detector.detect(canvas);
        detectedFaces = faces.length;
        if (faces.length === 1) {
          const box = faces[0].boundingBox;
          const area = (box.width * box.height) / (canvas.width * canvas.height);
          const centreX = (box.x ?? ((canvas.width - box.width) / 2)) + (box.width / 2);
          const centreY = (box.y ?? ((canvas.height - box.height) / 2)) + (box.height / 2);
          const centred = 1 - Math.min(1, Math.hypot(centreX - (canvas.width / 2), centreY - (canvas.height / 2)) / (Math.hypot(canvas.width, canvas.height) / 2));
          framingScore = Math.min(34, area * 160) + (centred * 18);
        }
      } catch { /* Browser face detection is optional; the server remains authoritative. */ }
    }
    // A browser detector that explicitly sees zero/multiple faces must not win
    // over a frame with one face. Unsupported browsers still use image quality.
    const facePenalty = detectedFaces !== undefined && detectedFaces !== 1 ? -1000 : 0;
    frames.push({ image: canvas.toDataURL("image/jpeg", 0.88), score: scoreCapture(canvas) + framingScore + facePenalty, detectedFaces });
    if (index < FRAME_COUNT - 1) await pause(280);
  }
  const best = frames.sort((a, b) => b.score - a.score)[0];
  if (best.detectedFaces !== undefined && best.detectedFaces !== 1) {
    throw new Error("Keep exactly one face centred in the camera, then try again.");
  }
  return best.image;
}

export default function FaceCapture({ mode, action, onComplete, onClose }: Props) {
  const video = useRef<HTMLVideoElement>(null); const stream = useRef<MediaStream | null>(null);
  const [steps, setSteps] = useState<string[]>(mode === "enrol" ? ENROL_STEPS : []);
  const [challengeId, setChallengeId] = useState("");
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
    setBusy(true);
    try {
      setError(""); setGuidance("Holding still — selecting the clearest frame…");
      const bestImage = await captureBestFrame(video.current);
      if (mode === "enrol") await api.post("/staff/face/enroll/", { images: [bestImage], device_token: deviceToken(), label: deviceLabel() });
      else { const { data } = await api.post("/attendance/face/verify/", { challenge_id: challengeId, images: [bestImage] }); close(); onComplete(data.verification_id, location ?? undefined); return; }
      close(); await onComplete();
    } catch (e) { setError(errorOf(e).message); }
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
    <div className="row"><button className="btn" disabled={busy} onClick={close}>Cancel</button><button className="btn primary" disabled={busy || !steps.length} onClick={capture}>{busy ? "Selecting best frame…" : "Capture and verify"}</button></div>
  </div></div>;
}
