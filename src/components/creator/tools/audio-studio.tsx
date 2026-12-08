"use client";

import { useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import JSZip from "jszip";
import { bufferToFormat, codecArgs, decodeFile, detectBPM, ffmpegLog, ffmpegRun, atempoChain, sliceBuffer, type OutFormat } from "@/lib/creator/audio";
import { apiGet, apiPost, apiUrl, fmtDuration } from "@/lib/creator/api";
import { downloadBlob, safeName } from "@/lib/creator/export";
import { Card, CopyButton, ErrorBox, Field, Range, Select, Spinner, Stat, Toggle } from "../ui";
import { AudioPicker, AudioResult, FileBar, FormatPicker, outName, Player, useObjectUrl } from "../AudioUI";

type StudioTool =
  | "stem-splitter" | "audio-mastering" | "audio-normalizer" | "track-analyzer"
  | "suno-lyrics-formatter" | "remix-variations" | "suno-downloader" | "music-distribution";

/** Count one use of a browser-side tool on the admin panel. Never blocks the tool. */
function track(tool: StudioTool) {
  apiPost("/studio/count", { tool }).catch(() => undefined);
}

const mb = (n: number) => `${(n / 1024 / 1024).toFixed(1)} MB`;
const MAX_UPLOAD = 40 * 1024 * 1024;

// ---------------------------------------------------------------- server jobs (stems, mastering)

type JobOut = { file: string; label: string; size: number };
type JobReport = { beforeLufs: number; beforeTp: number; afterLufs: number; afterTp: number };
type JobState = { state: "queued" | "running" | "done" | "error"; percent: number; error: string | null; ahead: number; outputs: JobOut[]; report?: JobReport | null };

function useServerJob() {
  const [phase, setPhase] = useState<"idle" | "uploading" | "working" | "done" | "error">("idle");
  const [upload, setUpload] = useState(0);
  const [job, setJob] = useState<JobState | null>(null);
  const [id, setId] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [started, setStarted] = useState(0);
  const timer = useRef<ReturnType<typeof setInterval> | null>(null);
  const stop = () => {
    if (timer.current) clearInterval(timer.current);
    timer.current = null;
  };
  useEffect(() => stop, []);

  const reset = () => {
    stop();
    setPhase("idle");
    setJob(null);
    setId(null);
    setError(null);
  };

  const start = (path: string, form: FormData) => {
    reset();
    setPhase("uploading");
    setUpload(0);
    setStarted(Date.now());
    const xhr = new XMLHttpRequest();
    xhr.open("POST", apiUrl(path));
    xhr.upload.onprogress = (e) => e.lengthComputable && setUpload(Math.round((e.loaded / e.total) * 100));
    xhr.onerror = () => { setPhase("error"); setError("Upload failed. Check your connection and try again."); };
    xhr.onload = () => {
      let data: { job?: string; detail?: string; error?: string } = {};
      try { data = JSON.parse(xhr.responseText); } catch { /* non-JSON */ }
      if (xhr.status >= 400 || !data.job) {
        setPhase("error");
        setError(xhr.status === 413 ? "File is too large. The limit is 40 MB." : data.detail || data.error || "Upload failed. Please try again.");
        return;
      }
      const jid = data.job;
      setId(jid);
      setPhase("working");
      const poll = async () => {
        try {
          const s = await apiGet<JobState>(`/studio/job/${jid}`);
          setJob(s);
          if (s.state === "done") { stop(); setPhase("done"); }
          if (s.state === "error") { stop(); setPhase("error"); setError(s.error || "Processing failed."); }
        } catch (e) {
          stop();
          setPhase("error");
          setError((e as Error).message);
        }
      };
      poll();
      timer.current = setInterval(poll, 2000);
    };
    xhr.send(form);
  };
  const fileUrl = (name: string) => (id ? apiUrl(`/studio/file/${id}/${name}`) : "");
  return { phase, upload, job, error, start, reset, fileUrl, started };
}

function Elapsed({ since }: { since: number }) {
  const [now, setNow] = useState(since);
  useEffect(() => {
    const t = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(t);
  }, []);
  return <>{fmtDuration(Math.max(0, Math.round((now - since) / 1000)))}</>;
}

function JobProgress({ s, what }: { s: ReturnType<typeof useServerJob>; what: string }) {
  if (s.phase === "uploading")
    return <Progress label={`Uploading… ${s.upload}%`} value={s.upload} />;
  if (s.phase !== "working") return null;
  const q = s.job?.state === "queued";
  return (
    <div className="space-y-2">
      <Progress
        label={q ? (s.job?.ahead ? `In the queue · ${s.job.ahead} song${s.job.ahead > 1 ? "s" : ""} ahead of you` : "Starting…") : `${what}… ${s.job?.percent ?? 0}%`}
        value={q ? 0 : s.job?.percent ?? 0}
      />
      <p className="text-xs text-gray-500">Time so far: <Elapsed since={s.started} /> · you can keep this tab open in the background.</p>
    </div>
  );
}

function Progress({ label, value }: { label: string; value: number }) {
  return (
    <div>
      <div className="flex justify-between text-sm font-semibold text-gray-700 mb-1"><span>{label}</span></div>
      <div className="h-3 rounded-full bg-gray-100 overflow-hidden">
        <div className="h-full bg-gradient-to-r from-red-500 to-pink-500 transition-all" style={{ width: `${Math.max(3, value)}%` }} />
      </div>
    </div>
  );
}

function OptionCards<T extends string>({ value, onChange, options }: { value: T; onChange: (v: T) => void; options: { v: T; title: string; sub: string }[] }) {
  return (
    <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
      {options.map((o) => (
        <button
          type="button"
          key={o.v}
          onClick={() => onChange(o.v)}
          className={`text-left rounded-xl border-2 p-4 transition ${value === o.v ? "border-red-500 bg-red-50" : "border-gray-200 bg-white hover:border-red-200"}`}
        >
          <div className="font-bold text-gray-900">{o.title}</div>
          <div className="text-sm text-gray-500 mt-0.5">{o.sub}</div>
        </button>
      ))}
    </div>
  );
}

function pickOne(f: File[], setFile: (f: File) => void, setErr: (e: string | null) => void) {
  if (f[0].size > MAX_UPLOAD) return setErr(`This file is ${mb(f[0].size)}. The limit is 40 MB — export it as MP3 first.`);
  setErr(null);
  setFile(f[0]);
}

// ---------------------------------------------------------------- 1. Stem Studio

export function StemStudio() {
  const [file, setFile] = useState<File | null>(null);
  const [stems, setStems] = useState<"2" | "4">("2");
  const [err, setErr] = useState<string | null>(null);
  const s = useServerJob();
  const busy = s.phase === "uploading" || s.phase === "working";
  return (
    <Card className="space-y-5">
      {!file ? (
        <>
          <AudioPicker onFile={(f) => pickOne(f, setFile, setErr)} label="Select a song" />
          <ErrorBox error={err} />
        </>
      ) : (
        <>
          <FileBar file={file} onReset={() => { setFile(null); s.reset(); }} />
          <OptionCards
            value={stems}
            onChange={(v) => !busy && setStems(v)}
            options={[
              { v: "2", title: "2 stems", sub: "Vocals + Instrumental (karaoke / acapella)" },
              { v: "4", title: "4 stems", sub: "Vocals, Drums, Bass, Other (melody)" },
            ]}
          />
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-gray-500 max-w-md">Runs on our server with the Demucs AI model. A 3-minute song takes about 3 minutes. Files are deleted automatically after 1 hour.</p>
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                const fd = new FormData();
                fd.append("file", file);
                fd.append("stems", stems);
                s.start("/studio/stems", fd);
              }}
              className="btn-primary disabled:opacity-50"
            >
              {busy ? "Separating…" : "Separate stems"}
            </button>
          </div>
          <JobProgress s={s} what="Separating" />
          <ErrorBox error={s.error} />
          {s.phase === "done" && s.job && (
            <div className="space-y-3">
              <p className="font-bold text-green-700">✓ Stems ready</p>
              {s.job.outputs.map((o) => (
                <div key={o.file} className="rounded-xl border border-gray-200 p-3 sm:p-4">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <span className="font-bold text-gray-900">{o.label}</span>
                    <a href={s.fileUrl(o.file)} download className="btn-success !px-4 !py-1.5 !text-sm">⬇ MP3 · {mb(o.size)}</a>
                  </div>
                  <audio controls preload="none" src={s.fileUrl(o.file)} className="w-full mt-2" />
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- 2. Mastering Studio

function ABPlayer({ a, b }: { a: string; b: string }) {
  const ra = useRef<HTMLAudioElement>(null);
  const rb = useRef<HTMLAudioElement>(null);
  const [side, setSide] = useState<"A" | "B">("B");
  const sideRef = useRef(side);
  const [playing, setPlaying] = useState(false);
  const [t, setT] = useState(0);
  const [dur, setDur] = useState(0);
  const el = (x: "A" | "B") => (x === "A" ? ra.current : rb.current);
  const swap = (to: "A" | "B") => {
    const from = el(sideRef.current), next = el(to);
    if (!from || !next || to === sideRef.current) return;
    next.currentTime = from.currentTime;
    if (!from.paused) { from.pause(); next.play().catch(() => undefined); }
    sideRef.current = to;
    setSide(to);
  };
  const toggle = () => {
    const cur = el(sideRef.current);
    if (!cur) return;
    if (cur.paused) cur.play().catch(() => undefined); else cur.pause();
  };
  const ev = (x: "A" | "B") => ({
    onTimeUpdate: (e: React.SyntheticEvent<HTMLAudioElement>) => { if (sideRef.current === x) setT(e.currentTarget.currentTime); },
    onLoadedMetadata: (e: React.SyntheticEvent<HTMLAudioElement>) => {
      const len = e.currentTarget.duration || 0;
      setDur((d) => Math.max(d, len));
    },
    onPlay: () => sideRef.current === x && setPlaying(true),
    onPause: () => sideRef.current === x && setPlaying(false),
    onEnded: () => setPlaying(false),
  });
  return (
    <div className="rounded-2xl border-2 border-gray-200 p-4 space-y-3">
      <audio ref={ra} src={a} preload="auto" {...ev("A")} />
      <audio ref={rb} src={b} preload="auto" {...ev("B")} />
      <div className="flex flex-wrap items-center gap-3">
        <button type="button" onClick={toggle} className="btn-primary !px-5 !py-2" aria-label={playing ? "Pause" : "Play"}>{playing ? "❚❚ Pause" : "▶ Play"}</button>
        <div className="inline-flex rounded-xl border-2 border-gray-200 overflow-hidden" role="group" aria-label="A/B compare">
          {(["A", "B"] as const).map((x) => (
            <button key={x} type="button" onClick={() => swap(x)} className={`px-4 py-2 text-sm font-bold ${side === x ? "bg-gray-900 text-white" : "bg-white text-gray-700"}`}>
              {x === "A" ? "A · Original" : "B · Mastered"}
            </button>
          ))}
        </div>
      </div>
      <input
        type="range"
        min={0}
        max={dur || 0}
        step={0.1}
        value={t}
        onChange={(e) => { const v = Number(e.target.value); [ra.current, rb.current].forEach((x) => x && (x.currentTime = v)); setT(v); }}
        className="w-full accent-red-500"
        aria-label="Seek"
      />
      <div className="flex justify-between text-xs text-gray-500"><span>{fmtDuration(Math.round(t))}</span><span>Switch A/B while playing to compare at the same spot</span><span>{fmtDuration(Math.round(dur))}</span></div>
    </div>
  );
}

const TARGETS: [string, string][] = [
  ["-14", "−14 LUFS · Spotify, YouTube, Apple Music"],
  ["-11", "−11 LUFS · louder, pop / Bollywood"],
  ["-9", "−9 LUFS · very loud, EDM / club"],
];

export function MasteringStudio() {
  const [file, setFile] = useState<File | null>(null);
  const [preset, setPreset] = useState<"warmth" | "precision">("warmth");
  const [target, setTarget] = useState("-14");
  const [err, setErr] = useState<string | null>(null);
  const s = useServerJob();
  const original = useObjectUrl(file);
  const busy = s.phase === "uploading" || s.phase === "working";
  const r = s.job?.report;
  return (
    <Card className="space-y-5">
      {!file ? (
        <>
          <AudioPicker onFile={(f) => pickOne(f, setFile, setErr)} label="Select your mix" />
          <ErrorBox error={err} />
        </>
      ) : (
        <>
          <FileBar file={file} onReset={() => { setFile(null); s.reset(); }} />
          <OptionCards
            value={preset}
            onChange={(v) => !busy && setPreset(v)}
            options={[
              { v: "warmth", title: "🔥 Analog Warmth", sub: "Fuller low end, smooth highs, gentle glue compression and soft saturation" },
              { v: "precision", title: "💎 Digital Precision", sub: "Tight bass, clear mids, crisp top, punchy compression and wider stereo" },
            ]}
          />
          <Field label="Target loudness">
            <Select value={target} onChange={setTarget} options={TARGETS} />
          </Field>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <p className="text-xs text-gray-500 max-w-md">Chain: EQ → compression → stereo width → loudness normalization → true-peak limiter (−1.2 dBTP). Files are deleted after 1 hour.</p>
            <button
              type="button"
              disabled={busy}
              onClick={() => {
                const fd = new FormData();
                fd.append("file", file);
                fd.append("preset", preset);
                fd.append("target", target);
                s.start("/studio/master", fd);
              }}
              className="btn-primary disabled:opacity-50"
            >
              {busy ? "Mastering…" : "Master my track"}
            </button>
          </div>
          <JobProgress s={s} what="Mastering" />
          <ErrorBox error={s.error} />
          {s.phase === "done" && s.job && original && (
            <div className="space-y-4">
              {r && (
                <div className="grid grid-cols-2 gap-3">
                  <Stat label="Before" value={`${r.beforeLufs.toFixed(1)} LUFS`} sub={`Peak ${r.beforeTp.toFixed(1)} dBTP`} />
                  <Stat label="After" value={`${r.afterLufs.toFixed(1)} LUFS`} sub={`Peak ${r.afterTp.toFixed(1)} dBTP`} />
                </div>
              )}
              <ABPlayer a={original} b={s.fileUrl("mastered.mp3")} />
              <div className="flex flex-wrap gap-2">
                {s.job.outputs.map((o) => (
                  <a key={o.file} href={s.fileUrl(o.file)} download className="btn-success !px-5 !py-2 !text-base">⬇ {o.label} · {mb(o.size)}</a>
                ))}
              </div>
              <p className="text-xs text-gray-500">Tip: the louder version often sounds “better” at first. Compare A and B at the same volume before you decide.</p>
            </div>
          )}
        </>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- 3. Audio Normalizer (ffmpeg.wasm, two-pass loudnorm)

type Measure = { input_i: string; input_tp: string; input_lra: string; input_thresh: string; target_offset: string };

async function measureLoudness(file: Blob, target: number): Promise<Measure> {
  const log = await ffmpegLog(file, ["-vn", "-af", `loudnorm=I=${target}:TP=-1:LRA=11:print_format=json`]);
  const m = log.match(/\{[^{}]*"input_i"[^{}]*\}/);
  if (!m) throw new Error("Could not measure loudness.");
  return JSON.parse(m[0]);
}

type NormRow = { file: File; state: "waiting" | "working" | "done" | "error"; before?: number; tp?: number; out?: Blob; error?: string };

export function AudioNormalizer() {
  const [rows, setRows] = useState<NormRow[]>([]);
  const [target, setTarget] = useState("-14");
  const [fmt, setFmt] = useState<OutFormat>("mp3");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const add = (files: File[]) => {
    const next = [...rows, ...files.map((file) => ({ file, state: "waiting" as const }))];
    setErr(next.length > 20 ? "Up to 20 files at a time. Only the first 20 were added." : null);
    setRows(next.slice(0, 20));
  };
  const patch = (i: number, p: Partial<NormRow>) => setRows((r) => r.map((x, j) => (j === i ? { ...x, ...p } : x)));
  const run = async () => {
    setBusy(true);
    track("audio-normalizer");
    const t = Number(target);
    for (let i = 0; i < rows.length; i++) {
      if (rows[i].state === "done") continue;
      patch(i, { state: "working", error: undefined });
      try {
        const m = await measureLoudness(rows[i].file, t);
        if (!Number.isFinite(Number(m.input_i)) || Number(m.input_i) < -70) throw new Error("This file is silent.");
        const ln = `loudnorm=I=${t}:TP=-1:LRA=11:measured_I=${m.input_i}:measured_TP=${m.input_tp}:measured_LRA=${m.input_lra}:measured_thresh=${m.input_thresh}:offset=${m.target_offset}:linear=true`;
        const out = await ffmpegRun([{ name: "input", data: rows[i].file }], ["-i", "input", "-vn", "-af", `${ln},aresample=44100,alimiter=limit=0.89:attack=5:release=50:level=disabled`, ...(fmt === "mp3" ? ["-c:a", "libmp3lame", "-b:a", "320k"] : codecArgs("wav"))], `output.${fmt}`);
        patch(i, { state: "done", before: Number(m.input_i), tp: Number(m.input_tp), out });
      } catch (e) {
        patch(i, { state: "error", error: (e as Error).message });
      }
    }
    setBusy(false);
  };
  const done = rows.filter((r) => r.out);
  const zip = async () => {
    const z = new JSZip();
    const used = new Set<string>();
    done.forEach((r) => {
      let n = outName(r.file, `${target.replace("-", "minus")}LUFS`, fmt);
      for (let k = 2; used.has(n); k++) n = outName(r.file, `${target.replace("-", "minus")}LUFS-${k}`, fmt);
      used.add(n);
      z.file(n, r.out!);
    });
    downloadBlob(await z.generateAsync({ type: "blob" }), `normalized-${target.replace("-", "minus")}LUFS.zip`);
  };
  return (
    <Card className="space-y-5">
      <AudioPicker multiple onFile={add} label={rows.length ? "Add more files" : "Select up to 20 files"} />
      <ErrorBox error={err} />
      {rows.length > 0 && (
        <>
          <div className="grid sm:grid-cols-2 gap-4 items-end">
            <Field label="Target loudness (true peak −1 dBTP)">
              <Select value={target} onChange={(v) => { setTarget(v); setRows((r) => r.map((x) => ({ ...x, state: "waiting", out: undefined }))); }} options={TARGETS} />
            </Field>
            <FormatPicker value={fmt} onChange={(v) => { setFmt(v); setRows((r) => r.map((x) => ({ ...x, state: "waiting", out: undefined }))); }} />
          </div>
          <div className="overflow-x-auto rounded-xl border border-gray-200">
            <table className="w-full text-sm">
              <thead className="bg-gray-50 text-left text-gray-600">
                <tr><th className="px-3 py-2">File</th><th className="px-3 py-2 whitespace-nowrap">Before</th><th className="px-3 py-2 whitespace-nowrap">Gain</th><th className="px-3 py-2">Status</th></tr>
              </thead>
              <tbody>
                {rows.map((r, i) => (
                  <tr key={i} className="border-t border-gray-100">
                    <td className="px-3 py-2 max-w-[9rem] sm:max-w-xs truncate">{r.file.name}</td>
                    <td className="px-3 py-2 whitespace-nowrap">{r.before !== undefined ? `${r.before.toFixed(1)} LUFS` : "—"}</td>
                    <td className="px-3 py-2 whitespace-nowrap">{r.before !== undefined ? `${(Number(target) - r.before >= 0 ? "+" : "")}${(Number(target) - r.before).toFixed(1)} dB` : "—"}</td>
                    <td className="px-3 py-2 whitespace-nowrap">
                      {r.state === "waiting" && (busy ? "Waiting" : <button type="button" className="text-gray-400 hover:text-red-600" onClick={() => setRows(rows.filter((_, j) => j !== i))}>✕ Remove</button>)}
                      {r.state === "working" && <span className="text-orange-600 font-semibold">Working…</span>}
                      {r.state === "done" && <button type="button" className="text-green-700 font-semibold" onClick={() => downloadBlob(r.out!, outName(r.file, `${target.replace("-", "minus")}LUFS`, fmt))}>✓ Download</button>}
                      {r.state === "error" && <span className="text-red-600" title={r.error}>Failed</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <span className="text-sm text-gray-500">{rows.length}/20 files · {done.length} done · processed in your browser</span>
            <div className="flex flex-wrap gap-2">
              {done.length > 0 && !busy && <button type="button" onClick={zip} className="btn-success !px-5 !py-2 !text-base">⬇ Download ZIP ({done.length})</button>}
              <button type="button" disabled={busy || done.length === rows.length} onClick={run} className="btn-primary disabled:opacity-50">{busy ? "Normalizing…" : "Normalize all"}</button>
            </div>
          </div>
          {busy && <Spinner label="Two-pass loudness normalization… first run loads the audio engine (~30 MB)" />}
        </>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- 4. Track Analyzer

function fft(re: Float32Array, im: Float32Array) {
  const n = re.length;
  for (let i = 1, j = 0; i < n; i++) {
    let bit = n >> 1;
    for (; j & bit; bit >>= 1) j ^= bit;
    j ^= bit;
    if (i < j) {
      [re[i], re[j]] = [re[j], re[i]];
      [im[i], im[j]] = [im[j], im[i]];
    }
  }
  for (let len = 2; len <= n; len <<= 1) {
    const ang = (-2 * Math.PI) / len, wr = Math.cos(ang), wi = Math.sin(ang);
    for (let i = 0; i < n; i += len) {
      let cr = 1, ci = 0;
      for (let k = 0; k < len / 2; k++) {
        const a = i + k, b = a + len / 2;
        const xr = re[b] * cr - im[b] * ci, xi = re[b] * ci + im[b] * cr;
        re[b] = re[a] - xr; im[b] = im[a] - xi;
        re[a] += xr; im[a] += xi;
        const t = cr * wr - ci * wi;
        ci = cr * wi + ci * wr;
        cr = t;
      }
    }
  }
}

function mono(buf: AudioBuffer) {
  const out = new Float32Array(buf.length);
  for (let c = 0; c < buf.numberOfChannels; c++) {
    const d = buf.getChannelData(c);
    for (let i = 0; i < d.length; i++) out[i] += d[i] / buf.numberOfChannels;
  }
  return out;
}

const NOTES = ["C", "C♯", "D", "E♭", "E", "F", "F♯", "G", "A♭", "A", "B♭", "B"];
const CAMELOT_MAJ = ["8B", "3B", "10B", "5B", "12B", "7B", "2B", "9B", "4B", "11B", "6B", "1B"];
const CAMELOT_MIN = ["5A", "12A", "7A", "2A", "9A", "4A", "11A", "6A", "1A", "8A", "3A", "10A"];
const PROFILE_MAJ = [6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88];
const PROFILE_MIN = [6.33, 2.68, 3.52, 5.38, 2.6, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17];

function corr(a: number[], b: number[]) {
  const ma = a.reduce((s, x) => s + x, 0) / a.length, mb2 = b.reduce((s, x) => s + x, 0) / b.length;
  let n = 0, da = 0, db = 0;
  for (let i = 0; i < a.length; i++) {
    n += (a[i] - ma) * (b[i] - mb2);
    da += (a[i] - ma) ** 2;
    db += (b[i] - mb2) ** 2;
  }
  return n / Math.sqrt(da * db || 1);
}

/** Krumhansl-Schmuckler key estimate from an averaged chromagram. */
function detectKey(x: Float32Array, sr: number) {
  const N = 8192, chroma = new Array(12).fill(0);
  const re = new Float32Array(N), im = new Float32Array(N);
  const win = new Float32Array(N).map((_, i) => 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / N));
  const maxFrames = 600, hop = Math.max(N, Math.floor((x.length - N) / maxFrames));
  const kLo = Math.ceil((60 * N) / sr), kHi = Math.floor((2000 * N) / sr);
  const pcOf = new Int8Array(kHi + 1);
  for (let k = kLo; k <= kHi; k++) pcOf[k] = ((Math.round(12 * Math.log2((k * sr) / N / 440)) % 12) + 12 + 9) % 12;
  for (let s = 0; s + N <= x.length; s += hop) {
    for (let i = 0; i < N; i++) { re[i] = x[s + i] * win[i]; im[i] = 0; }
    fft(re, im);
    for (let k = kLo; k <= kHi; k++) chroma[pcOf[k]] += Math.sqrt(re[k] * re[k] + im[k] * im[k]);
  }
  let best = { score: -2, root: 0, minor: false };
  for (let r = 0; r < 12; r++) {
    const rot = chroma.map((_, i) => chroma[(i + r) % 12]);
    const maj = corr(rot, PROFILE_MAJ), min = corr(rot, PROFILE_MIN);
    if (maj > best.score) best = { score: maj, root: r, minor: false };
    if (min > best.score) best = { score: min, root: r, minor: true };
  }
  return { name: `${NOTES[best.root]} ${best.minor ? "minor" : "major"}`, camelot: (best.minor ? CAMELOT_MIN : CAMELOT_MAJ)[best.root], confidence: best.score };
}

/** ITU-R BS.1770 integrated loudness with K-weighting (high shelf + high pass) and gating. */
async function integratedLufs(buf: AudioBuffer) {
  const ctx = new OfflineAudioContext(buf.numberOfChannels, buf.length, buf.sampleRate);
  const src = ctx.createBufferSource();
  src.buffer = buf;
  const shelf = ctx.createBiquadFilter();
  shelf.type = "highshelf";
  shelf.frequency.value = 1681;
  shelf.gain.value = 4;
  const hp = ctx.createBiquadFilter();
  hp.type = "highpass";
  hp.frequency.value = 38;
  hp.Q.value = 0.5;
  src.connect(shelf).connect(hp).connect(ctx.destination);
  src.start();
  const k = await ctx.startRendering();
  const block = Math.round(0.4 * k.sampleRate), hop = Math.round(0.1 * k.sampleRate);
  const chans = Array.from({ length: k.numberOfChannels }, (_, c) => k.getChannelData(c));
  const powers: number[] = [];
  for (let s = 0; s + block <= k.length; s += hop) {
    let z = 0;
    for (const d of chans) {
      let sum = 0;
      for (let i = s; i < s + block; i++) sum += d[i] * d[i];
      z += sum / block;
    }
    powers.push(z);
  }
  const lk = (p: number) => -0.691 + 10 * Math.log10(p || 1e-12);
  const abs = powers.filter((p) => lk(p) > -70);
  if (!abs.length) return -Infinity;
  const rel = lk(abs.reduce((a, b) => a + b, 0) / abs.length) - 10;
  const gated = abs.filter((p) => lk(p) > rel);
  return lk(gated.reduce((a, b) => a + b, 0) / gated.length);
}

function rmsWindows(x: Float32Array, sr: number, sec = 0.5) {
  const n = Math.round(sr * sec), out: number[] = [];
  for (let s = 0; s + n <= x.length; s += n) {
    let sum = 0;
    for (let i = s; i < s + n; i += 4) sum += x[i] * x[i];
    out.push(Math.sqrt(sum / (n / 4)));
  }
  return out;
}

function Spectrogram({ x, sr }: { x: Float32Array; sr: number }) {
  const ref = useRef<HTMLCanvasElement>(null);
  useEffect(() => {
    const c = ref.current;
    if (!c) return;
    const W = 720, H = 240, N = 2048;
    c.width = W;
    c.height = H;
    const g = c.getContext("2d")!;
    const img = g.createImageData(W, H);
    const re = new Float32Array(N), im = new Float32Array(N);
    const win = new Float32Array(N).map((_, i) => 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / N));
    const fMin = 30, fMax = Math.min(20000, sr / 2);
    const rowBin = Array.from({ length: H }, (_, y) => Math.min(N / 2 - 1, Math.round((fMin * Math.pow(fMax / fMin, (H - 1 - y) / (H - 1)) * N) / sr)));
    const color = (v: number) => {
      const t = Math.max(0, Math.min(1, v));
      return [Math.round(255 * Math.min(1, t * 1.8)), Math.round(255 * Math.max(0, t * 1.6 - 0.6)), Math.round(255 * (t < 0.4 ? t * 1.6 : Math.max(0, 1.3 - t * 1.5)))];
    };
    for (let col = 0; col < W; col++) {
      const s = Math.floor(((x.length - N) * col) / W);
      for (let i = 0; i < N; i++) { re[i] = (x[s + i] || 0) * win[i]; im[i] = 0; }
      fft(re, im);
      for (let y = 0; y < H; y++) {
        const k = rowBin[y];
        const db = 20 * Math.log10(Math.sqrt(re[k] * re[k] + im[k] * im[k]) / N + 1e-9);
        const [r, gg, b] = color((db + 100) / 80);
        const o = (y * W + col) * 4;
        img.data[o] = r; img.data[o + 1] = gg; img.data[o + 2] = b; img.data[o + 3] = 255;
      }
    }
    g.putImageData(img, 0, 0);
  }, [x, sr]);
  return (
    <div>
      <canvas ref={ref} className="w-full h-48 sm:h-60 rounded-xl bg-black" aria-label="Spectrogram" />
      <div className="flex justify-between text-[11px] text-gray-500 mt-1"><span>0:00</span><span>Low → high frequency (bottom → top), 30 Hz – 20 kHz</span><span>{fmtDuration(Math.round(x.length / sr))}</span></div>
    </div>
  );
}

type Analysis = { bpm: number; bpmConf: number; key: ReturnType<typeof detectKey>; lufs: number; peak: number; intro: number; dur: number; x: Float32Array; sr: number; hook15: number; hook30: number };

function bestWindow(rms: number[], winSec: number, from: number, dur: number) {
  const n = Math.round(winSec / 0.5);
  let best = Math.round(from / 0.5), bestSum = -1;
  for (let s = Math.round(from / 0.5); s + n <= rms.length; s++) {
    let sum = 0;
    for (let i = s; i < s + n; i++) sum += rms[i];
    if (sum > bestSum) { bestSum = sum; best = s; }
  }
  return Math.max(0, Math.min(best * 0.5, dur - winSec));
}

function fadeBuffer(buf: AudioBuffer, fadeIn = 0.3, fadeOut = 1) {
  const sr = buf.sampleRate, fi = Math.round(fadeIn * sr), fo = Math.round(fadeOut * sr);
  for (let c = 0; c < buf.numberOfChannels; c++) {
    const d = buf.getChannelData(c);
    for (let i = 0; i < fi && i < d.length; i++) d[i] *= i / fi;
    for (let i = 0; i < fo && i < d.length; i++) d[d.length - 1 - i] *= i / fo;
  }
  return buf;
}

export function TrackAnalyzer() {
  const [file, setFile] = useState<File | null>(null);
  const [buf, setBuf] = useState<AudioBuffer | null>(null);
  const [a, setA] = useState<Analysis | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [len, setLen] = useState<15 | 30>(15);
  const [start, setStart] = useState(0);
  const [fmt, setFmt] = useState<OutFormat>("mp3");
  const [hook, setHook] = useState<Blob | null>(null);
  const [cutting, setCutting] = useState(false);

  const analyze = async (f: File) => {
    setFile(f);
    setBusy(true);
    setErr(null);
    setA(null);
    setHook(null);
    try {
      const b = await decodeFile(f);
      setBuf(b);
      await new Promise((r) => setTimeout(r, 30));
      const x = mono(b);
      const { bpm, confidence } = detectBPM(b);
      let peak = 0;
      for (let c = 0; c < b.numberOfChannels; c++) {
        const d = b.getChannelData(c);
        for (let i = 0; i < d.length; i++) { const v = Math.abs(d[i]); if (v > peak) peak = v; }
      }
      const lufs = await integratedLufs(b);
      const rms = rmsWindows(x, b.sampleRate);
      const sorted = [...rms].sort((p, q) => p - q);
      const loud = sorted[Math.floor(sorted.length * 0.75)] || 0;
      let intro = 0;
      for (let i = 0; i + 4 <= rms.length; i++) {
        if ((rms[i] + rms[i + 1] + rms[i + 2] + rms[i + 3]) / 4 >= loud * 0.8) { intro = i * 0.5; break; }
      }
      const dur = b.duration;
      const from = intro < dur - 30 ? intro : 0;
      const res: Analysis = { bpm, bpmConf: confidence, key: detectKey(x, b.sampleRate), lufs, peak: 20 * Math.log10(peak || 1e-9), intro, dur, x, sr: b.sampleRate,
        hook15: bestWindow(rms, Math.min(15, dur), from, dur), hook30: bestWindow(rms, Math.min(30, dur), from, dur) };
      setA(res);
      setStart(len === 30 ? res.hook30 : res.hook15);
      track("track-analyzer");
    } catch (e) {
      setErr((e as Error).message || "Could not read this audio file.");
    } finally {
      setBusy(false);
    }
  };

  const cut = async () => {
    if (!buf || !a) return;
    setCutting(true);
    try {
      const end = Math.min(a.dur, start + len);
      setHook(await bufferToFormat(fadeBuffer(sliceBuffer(buf, start, end)), fmt));
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setCutting(false);
    }
  };

  return (
    <Card className="space-y-5">
      {!file ? (
        <AudioPicker onFile={(f) => analyze(f[0])} label="Select a track" />
      ) : (
        <>
          <FileBar file={file} onReset={() => { setFile(null); setBuf(null); setA(null); setHook(null); }} />
          {busy && <Spinner label="Analyzing tempo, key and loudness…" />}
          <ErrorBox error={err} />
          {a && (
            <>
              <div className="grid grid-cols-2 lg:grid-cols-3 gap-3">
                <Stat label="BPM" value={a.bpm || "—"} sub={a.bpmConf < 0.25 ? "Low confidence – check with Tap BPM" : "Detected tempo"} />
                <Stat label="Key" value={a.key.name} sub={`Camelot ${a.key.camelot}`} />
                <Stat label="Loudness" value={Number.isFinite(a.lufs) ? `${a.lufs.toFixed(1)} LUFS` : "Silent"} sub="Integrated (BS.1770)" />
                <Stat label="Peak" value={`${a.peak.toFixed(1)} dBFS`} sub={a.peak > -0.3 ? "Very close to clipping" : "Sample peak"} />
                <Stat label="Intro length" value={`${a.intro.toFixed(1)} s`} sub="Until the track reaches full energy" />
                <Stat label="Duration" value={fmtDuration(Math.round(a.dur))} sub={`${Math.round(a.sr / 100) / 10} kHz · ${buf?.numberOfChannels === 1 ? "mono" : "stereo"}`} />
              </div>
              <Spectrogram x={a.x} sr={a.sr} />
              <div className="rounded-2xl border-2 border-gray-200 p-4 space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <h3 className="font-bold text-gray-900">✂️ Hook cutter for Reels / Shorts</h3>
                  <div className="inline-flex rounded-xl border-2 border-gray-200 overflow-hidden">
                    {([15, 30] as const).map((l) => (
                      <button key={l} type="button" onClick={() => { setLen(l); setStart(l === 15 ? a.hook15 : a.hook30); setHook(null); }} className={`px-4 py-1.5 text-sm font-bold ${len === l ? "bg-gray-900 text-white" : "bg-white text-gray-700"}`}>{l} s</button>
                    ))}
                  </div>
                </div>
                <Range label={`Start (suggested: the most energetic ${len} s)`} value={Math.round(start * 10) / 10} onChange={(v) => { setStart(v); setHook(null); }} min={0} max={Math.max(0, Math.floor(a.dur - len))} step={0.5} suffix={` s · ${fmtDuration(Math.round(start))}–${fmtDuration(Math.round(Math.min(a.dur, start + len)))}`} />
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <FormatPicker value={fmt} onChange={(v) => { setFmt(v); setHook(null); }} />
                  <button type="button" disabled={cutting} onClick={cut} className="btn-primary disabled:opacity-50">{cutting ? "Cutting…" : `Cut ${len} s hook`}</button>
                </div>
                <AudioResult blob={hook} name={outName(file, `hook-${len}s`, fmt)} label={`${len}-second hook`} />
              </div>
            </>
          )}
        </>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- 5. Lyrics Formatter for Suno

const DEV_VOWELS: Record<string, string> = { अ: "a", आ: "aa", इ: "i", ई: "ee", उ: "u", ऊ: "oo", ऋ: "ri", ए: "e", ऐ: "ai", ओ: "o", औ: "au" };
const DEV_MATRAS: Record<string, string> = { "ा": "aa", "ि": "i", "ी": "ee", "ु": "u", "ू": "oo", "ृ": "ri", "े": "e", "ै": "ai", "ो": "o", "ौ": "au", "ॅ": "e", "ॉ": "o" };
const DEV_CONS: Record<string, string> = {
  क: "k", ख: "kh", ग: "g", घ: "gh", ङ: "n", च: "ch", छ: "chh", ज: "j", झ: "jh", ञ: "n", ट: "t", ठ: "th", ड: "d", ढ: "dh", ण: "n",
  त: "t", थ: "th", द: "d", ध: "dh", न: "n", प: "p", फ: "ph", ब: "b", भ: "bh", म: "m", य: "y", र: "r", ल: "l", व: "v", श: "sh", ष: "sh",
  स: "s", ह: "h", क़: "q", ख़: "kh", ग़: "gh", ज़: "z", ड़: "r", ढ़: "rh", फ़: "f", य़: "y",
};

/** Devanagari → readable Roman (Hinglish) with long vowels doubled and the final schwa dropped. */
function devToRoman(text: string) {
  const chars = [...text.normalize("NFC")];
  let out = "";
  for (let i = 0; i < chars.length; i++) {
    let ch = chars[i];
    if (chars[i + 1] === "़") { ch += "़"; i++; }
    if (DEV_CONS[ch] !== undefined) {
      out += DEV_CONS[ch];
      const nx = chars[i + 1];
      if (nx === "्") { i++; continue; }
      if (nx && DEV_MATRAS[nx]) { out += DEV_MATRAS[nx]; i++; continue; }
      const wordEnd = !nx || !/[\u0900-\u097F]/.test(nx) || nx === "ं" || nx === "ँ" || nx === "ः";
      if (!wordEnd || nx === "ं" || nx === "ँ") out += "a";
      else if (out.length <= 1 || /^[^aeiou]*$/.test(out.split(/\s/).pop() || "")) out += "a";
    } else if (DEV_VOWELS[ch]) out += DEV_VOWELS[ch];
    else if (ch === "ं" || ch === "ँ") out += "n";
    else if (ch === "ः") out += "h";
    else if (ch === "।" || ch === "॥") out += ".";
    else out += ch;
  }
  return out.replace(/(^|\s)([a-z])/g, (m) => m);
}

const HINGLISH: Record<string, string> = {
  h: "hai", hy: "hai", he: "hai", hn: "haan", nhi: "nahi", nai: "nahi", ni: "nahi", kr: "kar", kro: "karo", kru: "karu", krna: "karna", rha: "raha", rhi: "rahi",
  rhe: "rahe", gya: "gaya", gyi: "gayi", gye: "gaye", pr: "par", yr: "yaar", pyar: "pyaar", tm: "tum", hm: "hum", mai: "main", mjhe: "mujhe", tjhe: "tujhe",
  kyu: "kyun", kyo: "kyon", bht: "bahut", bhot: "bahut", ab: "ab", sb: "sab", thik: "theek", tik: "theek", dil: "dil", jaan: "jaan", kb: "kab", jb: "jab",
};

const VOWEL_RUN = /[aeiouy]+/g;
function englishSyllables(word: string) {
  const w = word.toLowerCase().replace(/[^a-z]/g, "");
  if (!w) return 0;
  if (w.length <= 3) return 1;
  const s = w.replace(/(?:[^laeiouy]es|ed|[^laeiouy]e)$/, "").replace(/^y/, "");
  return Math.max(1, (s.match(VOWEL_RUN) || []).length);
}
function hindiSyllables(word: string) {
  const c = [...word];
  let n = 0;
  for (let i = 0; i < c.length; i++) {
    if ((DEV_CONS[c[i]] !== undefined && c[i + 1] !== "्") || DEV_VOWELS[c[i]]) n++;
  }
  return Math.max(word.trim() ? 1 : 0, n);
}
function romanHindiSyllables(word: string) {
  const w = word.toLowerCase().replace(/[^a-z]/g, "");
  return w ? Math.max(1, (w.match(/aa|ee|oo|ai|au|[aeiou]/g) || []).length) : 0;
}
function lineSyllables(line: string, roman: "english" | "hinglish") {
  return line.split(/\s+/).reduce((s, w) => s + (/[\u0900-\u097F]/.test(w) ? hindiSyllables(w) : roman === "english" ? englishSyllables(w) : romanHindiSyllables(w)), 0);
}

function hyphenate(word: string) {
  const m = word.match(/^([^A-Za-z]*)([A-Za-z']+)([^A-Za-z]*)$/);
  if (!m || m[2].length < 7) return word;
  const w = m[2];
  const parts = w.replace(/([aeiouy]+)([^aeiouy\s'])(?=[^aeiouy\s']*[aeiouy])/gi, "$1-$2").split("-");
  return m[1] + (parts.length > 1 ? parts.join("-") : w) + m[3];
}

const cleanLine = (l: string) =>
  l.replace(/\[\d{1,2}:\d{2}(?:\.\d+)?\]/g, "").replace(/^\s*\d+[.)]\s+/, "").replace(/[ \t]+/g, " ").replace(/\s+([,.!?])/g, "$1").replace(/([!?.,])\1+/g, "$1").trim();
const norm = (s: string) => s.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, "");
const TAG = /^\s*[[(]\s*(intro|verse|pre-?chorus|chorus|hook|bridge|outro|drop|interlude|break|refrain)[^\])]*[\])]\s*$/i;

function similar(a: string[], b: string[]) {
  const x = norm(a.join(" ")), y = norm(b.join(" "));
  if (!x || !y) return false;
  if (x === y) return true;
  const sa = new Set(a.map(norm)), hits = b.filter((l) => sa.has(norm(l))).length;
  return hits / Math.max(a.length, b.length) >= 0.6;
}

function formatLyrics(raw: string, opts: { tags: boolean; roman: boolean; hinglishFix: boolean; hyphen: boolean; capital: boolean }) {
  let lines = raw.replace(/\r/g, "").split("\n").map(cleanLine);
  if (opts.roman) lines = lines.map(devToRoman);
  if (opts.hinglishFix) lines = lines.map((l) => l.split(" ").map((w) => { const k = w.toLowerCase().replace(/[^a-z]/g, ""); const r = HINGLISH[k]; return r && k === w.toLowerCase() ? r : r ? w.replace(new RegExp(k, "i"), r) : w; }).join(" "));
  if (opts.hyphen) lines = lines.map((l) => (/[\u0900-\u097F]/.test(l) || TAG.test(l) || /^\s*\[.*\]\s*$/.test(l) ? l : l.split(" ").map(hyphenate).join(" ")));
  if (opts.capital) lines = lines.map((l) => l.replace(/^([a-z])/, (c) => c.toUpperCase()));
  const blocks: { tag?: string; lines: string[] }[] = [];
  let cur: { tag?: string; lines: string[] } = { lines: [] };
  for (const l of lines) {
    if (!l) { if (cur.lines.length || cur.tag) blocks.push(cur); cur = { lines: [] }; continue; }
    if (TAG.test(l)) { if (cur.lines.length || cur.tag) blocks.push(cur); cur = { tag: l.replace(/[()]/g, "").replace(/^\s*\[?\s*/, "[").replace(/\s*\]?\s*$/, "]"), lines: [] }; continue; }
    cur.lines.push(l);
  }
  if (cur.lines.length || cur.tag) blocks.push(cur);
  // one giant block (no blank lines): split into 4-line stanzas
  if (blocks.length === 1 && !blocks[0].tag && blocks[0].lines.length > 8) {
    const all = blocks.pop()!.lines;
    for (let i = 0; i < all.length; i += 4) blocks.push({ lines: all.slice(i, i + 4) });
  }
  if (opts.tags && !blocks.some((b) => b.tag)) {
    const chorus = blocks.map((b, i) => blocks.some((o, j) => j !== i && similar(b.lines, o.lines)));
    const firstChorus = chorus.indexOf(true);
    let verse = 0, chorusSeen = 0;
    blocks.forEach((b, i) => {
      const last = i === blocks.length - 1;
      if (chorus[i]) { b.tag = "[Chorus]"; chorusSeen++; return; }
      if (i === 0 && b.lines.length <= 2 && blocks.length > 2) { b.tag = "[Intro]"; return; }
      if (last && blocks.length > 2 && (b.lines.length <= 2 || chorusSeen > 0) && i > 1) { b.tag = "[Outro]"; return; }
      if (chorusSeen >= 2 && firstChorus >= 0) { b.tag = "[Bridge]"; return; }
      if (firstChorus === -1 && blocks.length >= 3 && i === 1) { b.tag = "[Chorus]"; return; }
      b.tag = `[Verse ${++verse}]`;
    });
  }
  return blocks.map((b) => [b.tag, ...b.lines].filter(Boolean).join("\n")).join("\n\n");
}

const LYRIC_SAMPLE = `Raat bhar teri yaadon mein jaagta rha
Chand se bhi teri baatein main karta rha

Tu jo nhi to kuch bhi nhi
Dil ye mera tera h
Tu jo nhi to kuch bhi nhi
Har pal ab bas tera h

Subah ki dhoop mein tera chehra dikhe
Har gali har mod pe tera naam likhe

Tu jo nhi to kuch bhi nhi
Dil ye mera tera h
Tu jo nhi to kuch bhi nhi
Har pal ab bas tera h`;

export function LyricsFormatter() {
  const [text, setText] = useState("");
  const [opts, setOpts] = useState({ tags: true, roman: false, hinglishFix: true, hyphen: false, capital: true });
  const [roman, setRoman] = useState<"english" | "hinglish">("hinglish");
  const [out, setOut] = useState("");
  const hasDev = /[\u0900-\u097F]/.test(text);
  const set = (k: keyof typeof opts) => (v: boolean) => setOpts((o) => ({ ...o, [k]: v }));
  const rows = useMemo(() => out.split("\n").map((l) => ({ l, tag: TAG.test(l) || /^\[.*\]$/.test(l), n: l.trim() ? lineSyllables(l, roman) : 0 })), [out, roman]);
  return (
    <Card className="space-y-5">
      <Field label="Paste your lyrics (Hindi, Hinglish or English)">
        <textarea value={text} onChange={(e) => setText(e.target.value)} rows={10} className="input-field w-full font-mono text-sm" placeholder={LYRIC_SAMPLE} />
      </Field>
      <div className="grid sm:grid-cols-2 gap-2">
        <Toggle label="Add structure tags ([Intro], [Verse], [Chorus], [Bridge], [Outro])" checked={opts.tags} onChange={set("tags")} />
        <Toggle label="Capitalize the first letter of each line" checked={opts.capital} onChange={set("capital")} />
        <Toggle label={`Hindi script → Roman spelling${hasDev ? "" : " (for Devanagari lyrics)"}`} checked={opts.roman} onChange={set("roman")} />
        <Toggle label="Fix chat spellings (nhi → nahi, h → hai, rha → raha)" checked={opts.hinglishFix} onChange={set("hinglishFix")} />
        <Toggle label="Split long English words into syllables (beau-ti-ful)" checked={opts.hyphen} onChange={set("hyphen")} />
      </div>
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2 text-sm font-semibold text-gray-700">
          Syllables for Roman text:
          {(["hinglish", "english"] as const).map((r) => (
            <button key={r} type="button" onClick={() => setRoman(r)} className={`px-3 py-1.5 rounded-lg border ${roman === r ? "bg-red-500 text-white border-red-500" : "bg-white border-gray-300"}`}>{r === "hinglish" ? "Hinglish" : "English"}</button>
          ))}
        </div>
        <div className="flex gap-2">
          {!text && <button type="button" onClick={() => setText(LYRIC_SAMPLE)} className="rounded-xl border-2 border-gray-200 px-4 py-2 font-semibold text-gray-700">Try sample</button>}
          <button type="button" disabled={!text.trim()} onClick={() => { setOut(formatLyrics(text, opts)); track("suno-lyrics-formatter"); }} className="btn-primary disabled:opacity-50">Format lyrics</button>
        </div>
      </div>
      {out && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="font-bold text-gray-900">Formatted lyrics · {out.length} characters</h3>
            <CopyButton text={out} label="Copy for Suno" />
          </div>
          <div className="rounded-xl border border-gray-200 bg-gray-50 p-3 sm:p-4 font-mono text-sm overflow-x-auto">
            {rows.map((r, i) => (
              <div key={i} className={`flex gap-3 min-h-[1.25rem] ${r.tag ? "text-red-600 font-bold" : "text-gray-800"}`}>
                <span className="flex-1 whitespace-pre-wrap break-words">{r.l}</span>
                {!r.tag && r.n > 0 && <span className={`shrink-0 text-xs tabular-nums ${r.n > 14 ? "text-orange-600" : "text-gray-400"}`}>{r.n}</span>}
              </div>
            ))}
          </div>
          <p className="text-xs text-gray-500">Numbers on the right are syllables per line. Lines in the same section with similar counts are easier for AI singers to keep on rhythm; orange means a long line.</p>
        </div>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- 6. Remix Variations

type Variant = { name: string; pitch: number; tempo: number; tone: string; bass: number; treble: number };
const TONES: [string, string][] = [
  ["natural", "Natural"],
  ["warm", "Warm"],
  ["bright", "Bright"],
  ["airy", "Airy vocals"],
  ["lofi", "Lo-fi"],
  ["radio", "Old radio"],
];
const TONE_FILTER: Record<string, string> = {
  natural: "",
  warm: "equalizer=f=250:t=q:w=1:g=2,equalizer=f=6000:t=q:w=1:g=-2",
  bright: "equalizer=f=3000:t=q:w=1:g=2,treble=g=3:f=8000",
  airy: "equalizer=f=12000:t=q:w=0.8:g=4,equalizer=f=400:t=q:w=1:g=-2",
  lofi: "lowpass=f=5500,highpass=f=120,aecho=0.8:0.6:40:0.15",
  radio: "highpass=f=400,lowpass=f=3400,acompressor=threshold=-20dB:ratio=4",
};
const DEFAULT_VARIANTS: Variant[] = [
  { name: "Slowed & warm", pitch: -1, tempo: 0.92, tone: "warm", bass: 3, treble: -1 },
  { name: "Sped up & bright", pitch: 1, tempo: 1.1, tone: "bright", bass: 0, treble: 2 },
  { name: "Lo-fi", pitch: 0, tempo: 0.97, tone: "lofi", bass: 2, treble: 0 },
];

function variantFilter(v: Variant) {
  const f = Math.pow(2, v.pitch / 12);
  const parts = [v.pitch ? `aresample=44100,asetrate=${Math.round(44100 * f)},aresample=44100` : "", atempoChain(v.tempo / (v.pitch ? f : 1))];
  if (TONE_FILTER[v.tone]) parts.push(TONE_FILTER[v.tone]);
  if (v.bass) parts.push(`bass=g=${v.bass}:f=100`);
  if (v.treble) parts.push(`treble=g=${v.treble}:f=6000`);
  parts.push("alimiter=limit=0.95:level=disabled");
  return parts.filter(Boolean).join(",");
}

export function RemixVariations() {
  const [file, setFile] = useState<File | null>(null);
  const [vs, setVs] = useState<Variant[]>(DEFAULT_VARIANTS);
  const [outs, setOuts] = useState<(Blob | null)[]>([null, null, null]);
  const [busy, setBusy] = useState(-1);
  const [err, setErr] = useState<string | null>(null);
  const [fmt, setFmt] = useState<OutFormat>("mp3");
  const upd = (i: number, p: Partial<Variant>) => { setVs((x) => x.map((v, j) => (j === i ? { ...v, ...p } : v))); setOuts((o) => o.map((b, j) => (j === i ? null : b))); };
  const run = async () => {
    if (!file) return;
    setErr(null);
    track("remix-variations");
    for (let i = 0; i < 3; i++) {
      setBusy(i);
      try {
        const b = await ffmpegRun([{ name: "input", data: file }], ["-i", "input", "-vn", "-af", variantFilter(vs[i]), ...codecArgs(fmt)], `output.${fmt}`);
        setOuts((o) => o.map((x, j) => (j === i ? b : x)));
      } catch (e) {
        setErr(`${vs[i].name}: ${(e as Error).message}`);
      }
    }
    setBusy(-1);
  };
  return (
    <Card className="space-y-5">
      {!file ? (
        <AudioPicker onFile={(f) => { setFile(f[0]); setOuts([null, null, null]); }} label="Select your song" />
      ) : (
        <>
          <FileBar file={file} onReset={() => { setFile(null); setOuts([null, null, null]); }} />
          <Player src={file} />
          <div className="grid lg:grid-cols-3 gap-4">
            {vs.map((v, i) => (
              <div key={i} className="rounded-2xl border-2 border-gray-200 p-4 space-y-3 min-w-0">
                <input value={v.name} onChange={(e) => upd(i, { name: e.target.value })} className="input-field w-full font-bold" aria-label={`Version ${i + 1} name`} />
                <Range label="Pitch" value={v.pitch} onChange={(x) => upd(i, { pitch: x })} min={-6} max={6} step={0.5} suffix=" st" />
                <Range label="Tempo" value={v.tempo} onChange={(x) => upd(i, { tempo: x })} min={0.7} max={1.3} step={0.01} suffix="x" />
                <Field label="Voice tone">
                  <Select value={v.tone} onChange={(x) => upd(i, { tone: x })} options={TONES} />
                </Field>
                <Range label="Bass" value={v.bass} onChange={(x) => upd(i, { bass: x })} min={-6} max={6} step={1} suffix=" dB" />
                <Range label="Treble" value={v.treble} onChange={(x) => upd(i, { treble: x })} min={-6} max={6} step={1} suffix=" dB" />
                {busy === i && <Spinner label="Rendering…" />}
                {outs[i] && <AudioResult blob={outs[i]} name={outName(file, safeName(v.name) || `version-${i + 1}`, fmt)} label={`Version ${i + 1}`} />}
              </div>
            ))}
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <FormatPicker value={fmt} onChange={(x) => { setFmt(x); setOuts([null, null, null]); }} />
            <button type="button" disabled={busy >= 0} onClick={run} className="btn-primary disabled:opacity-50">{busy >= 0 ? `Making version ${busy + 1} of 3…` : "Make 3 versions"}</button>
          </div>
          {busy >= 0 && <p className="text-xs text-gray-500">Processed in your browser. The first run loads the audio engine (~30 MB).</p>}
          <ErrorBox error={err} />
          <p className="text-xs text-gray-500">Use this on your own songs or songs you have the rights to. Changing pitch or tempo does not change who owns a song.</p>
        </>
      )}
    </Card>
  );
}

// ---------------------------------------------------------------- 7. Suno Downloader

type SunoInfo = { id: string; title: string; artist: string; handle: string; cover: string; tags: string; duration?: number; model: string; audio: boolean; share?: string };

export function SunoDownloader() {
  const [url, setUrl] = useState("");
  const [info, setInfo] = useState<SunoInfo | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const look = async (u: string) => {
    if (!u.trim()) return;
    setBusy(true);
    setErr(null);
    setInfo(null);
    try {
      setInfo(await apiGet<SunoInfo>("/studio/suno", { url: u.trim() }));
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  const file = (fmt: string) => (info ? apiUrl(`/studio/suno/file?id=${info.id}&fmt=${fmt}${info.share ? `&sh=${encodeURIComponent(info.share)}` : ""}`) : "");
  return (
    <Card className="space-y-5">
      <form onSubmit={(e) => { e.preventDefault(); look(url); }} className="flex flex-col sm:flex-row gap-3">
        <input
          value={url}
          onChange={(e) => setUrl(e.target.value)}
          onPaste={(e) => { const t = e.clipboardData.getData("text").trim(); if (/suno\.com\//i.test(t)) { e.preventDefault(); setUrl(t); look(t); } }}
          className="input-field flex-1"
          placeholder="Paste a suno.com song or share link, e.g. https://suno.com/s/…"
          inputMode="url"
        />
        <button type="submit" disabled={busy} className="btn-primary disabled:opacity-50">{busy ? "Reading…" : "Get song"}</button>
      </form>
      {busy && <Spinner label="Reading the song from Suno…" />}
      <ErrorBox error={err} />
      {info && (
        <div className="grid sm:grid-cols-[200px,1fr] gap-5 items-start">
          {/* eslint-disable-next-line @next/next/no-img-element */}
          {info.cover ? <img src={info.cover} alt={`${info.title} cover art`} className="w-full sm:w-[200px] aspect-square object-cover rounded-2xl border border-gray-200" /> : <div />}
          <div className="space-y-3 min-w-0">
            <div>
              <h3 className="text-xl font-extrabold text-gray-900 break-words">{info.title}</h3>
              <p className="text-gray-500">{info.artist}{info.handle && info.handle !== info.artist ? ` · @${info.handle}` : ""}{info.duration ? ` · ${fmtDuration(Math.round(info.duration))}` : ""}</p>
              {info.tags && <p className="text-sm text-gray-500 mt-1 break-words">{info.tags}</p>}
            </div>
            <div className="flex flex-wrap gap-2">
              {info.audio && <a href={file("mp3")} download className="btn-success !px-5 !py-2 !text-base">⬇ MP3 320 kbps</a>}
              {info.audio && <a href={file("wav")} download className="btn-primary !px-5 !py-2 !text-base">⬇ WAV</a>}
              {info.cover && <a href={file("cover")} download className="rounded-xl border-2 border-gray-200 px-5 py-2 font-semibold text-gray-700 hover:border-red-300">🖼️ Cover art</a>}
            </div>
            {info.audio ? (
              <p className="text-xs text-gray-500">The first MP3/WAV download takes a few seconds while we convert the song.</p>
            ) : (
              <p className="rounded-xl bg-amber-50 border border-amber-200 px-3 py-2 text-sm text-amber-800">
                Suno only plays this song as a protected stream and doesn&apos;t offer it as a public download, so we can&apos;t give you the audio file. The cover art and details above are free to download. If this is your song, sign in on suno.com, open it in your <b>Library</b> and use <b>⋯ → Download → MP3 Audio</b> (WAV needs a paid Suno plan).
              </p>
            )}
          </div>
        </div>
      )}
      <div className="rounded-xl bg-gray-50 border border-gray-100 p-4 text-sm text-gray-600 space-y-1">
        <p>Download songs you made or have permission to use. Suno&apos;s own terms decide how a song may be used.</p>
        <p>Need a song from YouTube instead? Use the <Link href="/youtube-downloader" className="font-semibold text-red-600 hover:underline">YouTube Downloader</Link> or <Link href="/youtube-to-mp3" className="font-semibold text-red-600 hover:underline">YouTube to MP3</Link>.</p>
      </div>
    </Card>
  );
}

// ---------------------------------------------------------------- 8. Distribution (Release your music)

const STORES = ["Spotify", "Apple Music", "YouTube Music", "JioSaavn", "Amazon Music", "Wynk", "Gaana", "Instagram & Facebook", "Hungama", "Deezer", "TikTok", "150+ more"];

export function MusicDistribution() {
  const [f, setF] = useState({ name: "", email: "", phone: "", artist: "", title: "", releaseType: "Single", tracks: 1, language: "Hindi", genre: "", releaseDate: "", link: "", aiUsed: "No", message: "", rights: false, website: "" });
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [done, setDone] = useState<number | null>(null);
  const set = (k: keyof typeof f) => (e: { target: { value: string } }) => setF((x) => ({ ...x, [k]: e.target.value }));
  const submit = async () => {
    setBusy(true);
    setErr(null);
    try {
      const r = await apiPost<{ id: number }>("/studio/distribution", f);
      setDone(r.id ?? 0);
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="space-y-6">
      <Card className="space-y-5">
        <h2 className="text-2xl font-extrabold text-gray-900">Release your music on every store</h2>
        <p className="text-gray-600">Bainsla Music helps independent artists put their songs on streaming platforms and YouTube. Send us your release details and our team will contact you with the next steps and pricing.</p>
        <div className="grid sm:grid-cols-3 gap-3">
          {[["1", "Send the request", "Fill the form below with your song details."], ["2", "We review & contact you", "Our team checks the audio, artwork and rights and replies by email or phone."], ["3", "Your song goes live", "We deliver it to the stores you choose on your release date."]].map(([n, t, d]) => (
            <div key={n} className="rounded-xl border border-gray-200 p-4">
              <div className="w-8 h-8 rounded-full bg-red-500 text-white font-bold flex items-center justify-center mb-2">{n}</div>
              <div className="font-bold text-gray-900">{t}</div>
              <p className="text-sm text-gray-500 mt-1">{d}</p>
            </div>
          ))}
        </div>
        <div>
          <h3 className="font-bold text-gray-900 mb-2">Stores</h3>
          <div className="flex flex-wrap gap-2">{STORES.map((s) => <span key={s} className="rounded-full bg-gray-100 px-3 py-1 text-sm font-semibold text-gray-700">{s}</span>)}</div>
        </div>
        <div>
          <h3 className="font-bold text-gray-900 mb-2">What you need</h3>
          <ul className="list-disc pl-5 text-sm text-gray-600 space-y-1">
            <li>Final mastered audio (WAV preferred, 44.1 kHz, 16-bit or higher).</li>
            <li>Cover art, 3000 × 3000 px JPG, with no logos of stores or social media.</li>
            <li>Song title, artist name, language, composer and lyricist names.</li>
            <li>You must own the rights to the music, lyrics and artwork. Songs made with AI tools must follow each store&apos;s AI policy, and some stores may refuse them.</li>
          </ul>
        </div>
      </Card>

      <Card className="space-y-4">
        <h2 className="text-xl font-extrabold text-gray-900">Distribution request</h2>
        {done !== null ? (
          <div className="success-msg !text-left">
            <p className="!m-0 font-bold">✓ Request sent{done ? ` (#${done})` : ""}</p>
            <p className="!m-0 mt-1 text-sm">Thanks! Our team will contact you on {f.email}{f.phone ? ` or ${f.phone}` : ""}.</p>
          </div>
        ) : (
          <form onSubmit={(e) => { e.preventDefault(); submit(); }} className="space-y-4">
            <div className="grid sm:grid-cols-2 gap-4">
              <Field label="Your name *"><input required value={f.name} onChange={set("name")} className="input-field w-full" autoComplete="name" /></Field>
              <Field label="Email *"><input required type="email" value={f.email} onChange={set("email")} className="input-field w-full" autoComplete="email" /></Field>
              <Field label="Phone / WhatsApp"><input value={f.phone} onChange={set("phone")} className="input-field w-full" autoComplete="tel" inputMode="tel" /></Field>
              <Field label="Artist name *"><input required value={f.artist} onChange={set("artist")} className="input-field w-full" /></Field>
              <Field label="Song / release title *"><input required value={f.title} onChange={set("title")} className="input-field w-full" /></Field>
              <Field label="Release type"><Select value={f.releaseType} onChange={(v) => setF((x) => ({ ...x, releaseType: v }))} options={[["Single", "Single"], ["EP", "EP (2–6 songs)"], ["Album", "Album"]]} /></Field>
              <Field label="Number of songs"><input type="number" min={1} max={50} value={f.tracks} onChange={(e) => setF((x) => ({ ...x, tracks: Number(e.target.value) }))} className="input-field w-full" /></Field>
              <Field label="Language"><input value={f.language} onChange={set("language")} className="input-field w-full" /></Field>
              <Field label="Genre"><input value={f.genre} onChange={set("genre")} className="input-field w-full" placeholder="Haryanvi, Pop, Devotional…" /></Field>
              <Field label="Preferred release date"><input type="date" value={f.releaseDate} onChange={set("releaseDate")} className="input-field w-full" /></Field>
              <Field label="Was AI used to make the song?"><Select value={f.aiUsed} onChange={(v) => setF((x) => ({ ...x, aiUsed: v }))} options={[["No", "No"], ["Partly", "Partly (e.g. AI vocals or music)"], ["Fully", "Fully AI-generated"]]} /></Field>
              <Field label="Audio link (Google Drive, Dropbox…)"><input value={f.link} onChange={set("link")} className="input-field w-full" placeholder="https://" inputMode="url" /></Field>
            </div>
            <Field label="Message"><textarea value={f.message} onChange={set("message")} rows={3} className="input-field w-full" placeholder="Anything else we should know" /></Field>
            <input tabIndex={-1} autoComplete="off" value={f.website} onChange={set("website")} className="hidden" aria-hidden />
            <Toggle label="I own the rights to this music, lyrics and artwork (or have permission to release them)." checked={f.rights} onChange={(v) => setF((x) => ({ ...x, rights: v }))} />
            <ErrorBox error={err} />
            <button type="submit" disabled={busy || !f.rights} className="btn-primary disabled:opacity-50">{busy ? "Sending…" : "Send request"}</button>
          </form>
        )}
      </Card>
    </div>
  );
}
