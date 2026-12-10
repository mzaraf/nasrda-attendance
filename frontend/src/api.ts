import axios from "axios";

const csrf = () =>
  document.cookie.split("; ").find((c) => c.startsWith("csrftoken="))?.split("=")[1] ?? "";

export const api = axios.create({ baseURL: "/api", withCredentials: true });
api.interceptors.request.use((cfg) => {
  cfg.headers["X-CSRFToken"] = csrf();
  return cfg;
});

export type ApiError = { code: string; message: string };

// Two shapes come back from the backend: our own DomainError responses ({code, message} — see
// apps/core/errors.py), and DRF's default serializer validation errors ({field: ["msg", ...]} or
// {"detail": "msg"}), which every ModelViewSet raises automatically and which don't have a `code`.
// Without handling the second shape, any plain validation failure (e.g. a bad geofence polygon,
// a duplicate campus name) fell through to a generic "Something went wrong" — which reads exactly
// like a crash even though the server responded correctly with a specific, useful message.
export const errorOf = (e: any): ApiError => {
  const data = e?.response?.data;
  const status = e?.response?.status;
  // Reverse proxies commonly return an empty HTML 413 response before Django
  // can send its usual {code, message} JSON. Translate it for every upload UI.
  if (status === 413) return { code: "UPLOAD_TOO_LARGE", message: "The uploaded file is too large. Use a file of 10 MB or smaller, or ask the administrator to increase the server upload limit." };
  if (status === 429) return { code: "RATE_LIMITED", message: "Too many requests. Please wait a moment and try again." };
  if (data?.code) return data;
  if (data && typeof data === "object") {
    if (typeof data.detail === "string") return { code: "VALIDATION", message: data.detail };
    const parts = Object.entries(data).flatMap(([field, msgs]) =>
      (Array.isArray(msgs) ? msgs : [msgs]).map((m) => (field === "non_field_errors" ? String(m) : `${field}: ${m}`))
    );
    if (parts.length) return { code: "VALIDATION", message: parts.join(" ") };
  }
  if (!navigator.onLine || e?.code === "ERR_NETWORK")
    return { code: "OFFLINE", message: "Internet connection is required to verify and record attendance." };
  return { code: e?.code ?? "UNKNOWN", message: e?.message ?? "Something went wrong. Please try again." };
};
