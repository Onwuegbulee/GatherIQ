"use client";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import {
  AlertTriangle,
  CheckCircle2,
  Eye,
  ImagePlus,
  Info,
  Loader2,
  PauseCircle,
  RefreshCw,
  RotateCcw,
  ShieldAlert,
  Square,
  Trash2,
  UploadCloud,
  XCircle,
} from "lucide-react";
import { Modal } from "@/components/ui/modal";
import { Badge } from "@/components/ui/badge";
import { buttonVariants } from "@/components/ui/button";
import { useApp } from "@/context/app-context";
import type { DetectionMode } from "@/hooks/use-attendance-session";
import { api } from "@/lib/api";
import {
  MAX_BATCH_IMAGES,
  prepareImageForUpload,
  resetBatchItemsForMode,
  summarizeBatch,
  type BatchImageItem,
  type RejectedBatchFile,
  getFileSignature,
  validateBatchFiles,
} from "@/lib/batch-attendance";
import { cn } from "@/lib/utils";
import type { AttendanceRecord, SessionDraft } from "@/lib/types";

type BatchRunPhase = "idle" | "running" | "recovering" | "paused_user" | "paused_error" | "done";

interface BatchUploadModalProps {
  open: boolean;
  onClose: () => void;
  draft: SessionDraft;
  initialMode: DetectionMode;
  onModeChange: (mode: DetectionMode) => void;
  elapsedSeconds: number;
  onSaved?: (record: AttendanceRecord) => void;
}

export function BatchUploadModal({
  open,
  onClose,
  draft,
  initialMode,
  onModeChange,
  elapsedSeconds,
  onSaved,
}: BatchUploadModalProps) {
  const { saveRecord, setResult, setDraft, refreshData } = useApp();
  const router = useRouter();

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const itemsRef = useRef<BatchImageItem[]>([]);
  const runLockRef = useRef(false);
  const stopRequestedRef = useRef(false);
  const saveLockRef = useRef(false);
  const activeItemIdRef = useRef<string | null>(null);
  const unmountedRef = useRef(false);

  const [items, setItems] = useState<BatchImageItem[]>([]);
  const updateItems = useCallback((updater: (prev: BatchImageItem[]) => BatchImageItem[]) => {
    setItems((prev) => {
      const next = updater(prev);
      itemsRef.current = next;
      return next;
    });
  }, []);

  const [batchMode, setBatchMode] = useState<DetectionMode>(initialMode);
  const [phase, setPhase] = useState<BatchRunPhase>("idle");
  const [pausingAfterCurrent, setPausingAfterCurrent] = useState(false);
  const [confirmCancelBatch, setConfirmCancelBatch] = useState(false);
  const [isDragging, setIsDragging] = useState(false);
  const [rejectedFiles, setRejectedFiles] = useState<RejectedBatchFile[]>([]);
  const [modeNotice, setModeNotice] = useState<string | null>(null);
  const [retryingId, setRetryingId] = useState<string | null>(null);
  const [previewAnnotatedItem, setPreviewAnnotatedItem] = useState<BatchImageItem | null>(null);

  // Memory telemetry reported by backend
  const [maxBatchLimit, setMaxBatchLimit] = useState<number>(MAX_BATCH_IMAGES);
  const [rssMb, setRssMb] = useState<number | null>(null);
  const [memoryThresholdMb, setMemoryThresholdMb] = useState<number>(475);
  const [memoryWarning, setMemoryWarning] = useState<string | null>(null);

  // Save state
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);
  const [savedRecordId, setSavedRecordId] = useState<string | null>(null);
  const [savedCount, setSavedCount] = useState<number>(0);

  // Keep mode synced when modal opens while idle
  useEffect(() => {
    if (open && phase === "idle" && items.length === 0) {
      setBatchMode(initialMode);
    }
  }, [open, initialMode, phase, items.length]);

  // Fetch backend CV configuration/limits when modal opens
  useEffect(() => {
    if (!open) return;
    api.cv
      .status()
      .then((st) => {
        if (st.max_batch_images > 0) setMaxBatchLimit(Math.min(MAX_BATCH_IMAGES, st.max_batch_images));
        if (st.rss_mb > 0) setRssMb(st.rss_mb);
        if (st.memory_threshold_mb > 0) setMemoryThresholdMb(st.memory_threshold_mb);
      })
      .catch(() => {
        // Fallback silently to static client defaults
      });
  }, [open]);

  // Track mount lifecycle and revoke object URLs on unmount to avoid browser memory leaks
  useEffect(() => {
    unmountedRef.current = false;
    return () => {
      unmountedRef.current = true;
      stopRequestedRef.current = true;
      for (const item of itemsRef.current) {
        URL.revokeObjectURL(item.previewUrl);
      }
    };
  }, []);

  const summary = useMemo(() => summarizeBatch(items), [items]);
  const processedCount = summary.completedCount + summary.failedCount;
  const isBusy = phase === "running" || phase === "recovering" || retryingId !== null;
  const progressPct = summary.totalSelected > 0 ? Math.round((processedCount / summary.totalSelected) * 100) : 0;
  const activeItemIdx = useMemo(() => {
    const idx = items.findIndex((it) => it.status === "processing");
    if (idx >= 0) return idx + 1;
    const waitIdx = items.findIndex((it) => it.status === "waiting");
    return waitIdx >= 0 ? waitIdx + 1 : summary.totalSelected;
  }, [items, summary.totalSelected]);

  const addFiles = useCallback(
    (fileList: FileList | File[]) => {
      if (savedRecordId) return;
      const incoming = Array.from(fileList);
      if (incoming.length === 0) return;

      const { accepted, rejected } = validateBatchFiles(incoming, itemsRef.current, maxBatchLimit);
      setRejectedFiles(rejected);

      if (accepted.length > 0) {
        const added: BatchImageItem[] = accepted.map((file) => ({
          id: `${Date.now()}-${Math.random().toString(36).slice(2, 9)}`,
          signature: getFileSignature(file),
          file,
          fileName: file.name,
          fileSize: file.size,
          previewUrl: URL.createObjectURL(file),
          status: "waiting",
          count: null,
          confidence: null,
          latencyMs: null,
          annotatedImage: null,
          error: null,
          message: null,
          modeUsed: null,
        }));
        updateItems((prev) => [...prev, ...added]);
        setConfirmCancelBatch(false);
        setSaveError(null);
        setMemoryWarning(null);
        setPhase((p) => (p === "done" || p === "paused_user" || p === "paused_error" ? "idle" : p));
      }
    },
    [maxBatchLimit, savedRecordId, updateItems]
  );

  const handleModeSelect = (nextMode: DetectionMode) => {
    if (isBusy || nextMode === batchMode || savedRecordId) return;
    setBatchMode(nextMode);
    onModeChange(nextMode);
    setMemoryWarning(null);
    setSaveError(null);
    setConfirmCancelBatch(false);

    const hasResults = itemsRef.current.some((it) => it.status === "completed" || it.status === "failed");
    if (hasResults) {
      updateItems((prev) => resetBatchItemsForMode(prev));
      setPhase("idle");
      setModeNotice(
        `Switched to ${nextMode === "crowd" ? "Dense Crowd" : "Standard"} Mode. Queued photos are automatically reprocessing under the selected mode.`
      );
    } else {
      setModeNotice(null);
    }
  };

  const removeItem = (id: string) => {
    if (savedRecordId) return;
    const target = itemsRef.current.find((it) => it.id === id);
    if (!target || target.status === "processing") return;
    URL.revokeObjectURL(target.previewUrl);
    updateItems((prev) => prev.filter((it) => it.id !== id));
    if (previewAnnotatedItem?.id === id) setPreviewAnnotatedItem(null);
  };

  const clearAllItems = () => {
    if (isBusy) return;
    for (const item of itemsRef.current) {
      URL.revokeObjectURL(item.previewUrl);
    }
    updateItems(() => []);
    setRejectedFiles([]);
    setModeNotice(null);
    setMemoryWarning(null);
    setSaveError(null);
    setSavedRecordId(null);
    setConfirmCancelBatch(false);
    setPausingAfterCurrent(false);
    setPhase("idle");
  };

  const processSingleItem = useCallback(async (item: BatchImageItem, mode: DetectionMode) => {
    updateItems((prev) =>
      prev.map((it) =>
        it.id === item.id ? { ...it, status: "processing", error: null, message: null } : it
      )
    );

    let dataUrl: string | null = null;
    try {
      dataUrl = await prepareImageForUpload(item.file);
      // Intentionally omit session_id so individual images do NOT overwrite or save the session early.
      const res = await api.cv.detectImage(dataUrl, undefined, mode);
      dataUrl = null; // Release encoded base64 payload immediately

      if (unmountedRef.current) {
        return { ok: false as const, memoryPressure: false, rssMb: 0 };
      }

      if (typeof res.rss_mb === "number" && res.rss_mb > 0) setRssMb(res.rss_mb);
      if (typeof res.memory_threshold_mb === "number" && res.memory_threshold_mb > 0) {
        setMemoryThresholdMb(res.memory_threshold_mb);
      }

      if (!res.is_genuine_ai) {
        updateItems((prev) =>
          prev.map((it) =>
            it.id === item.id
              ? {
                  ...it,
                  status: "failed",
                  count: null,
                  error: res.message || "AI detection unavailable for this image.",
                  modeUsed: mode,
                }
              : it
          )
        );
        return { ok: false as const, memoryPressure: Boolean(res.memory_pressure), rssMb: res.rss_mb ?? 0 };
      }

      const detectedCount = Math.max(0, Math.round(res.count));
      updateItems((prev) =>
        prev.map((it) =>
          it.id === item.id
            ? {
                ...it,
                status: "completed",
                count: detectedCount,
                confidence: res.confidence,
                latencyMs: res.latency_ms,
                annotatedImage: res.annotated_image || null,
                error: null,
                message: res.message,
                modeUsed: mode,
              }
            : it
        )
      );

      return { ok: true as const, memoryPressure: Boolean(res.memory_pressure), rssMb: res.rss_mb ?? 0 };
    } catch (err: any) {
      dataUrl = null;
      if (unmountedRef.current) {
        return { ok: false as const, memoryPressure: false, rssMb: 0 };
      }
      const errMsg = err?.message || "Could not process this image.";
      updateItems((prev) =>
        prev.map((it) =>
          it.id === item.id
            ? {
                ...it,
                status: "failed",
                count: null,
                error: errMsg,
                modeUsed: mode,
              }
            : it
        )
      );
      return { ok: false as const, memoryPressure: false, rssMb: 0 };
    }
  }, [updateItems]);

  const ensurePipelineReady = useCallback(async (mode: DetectionMode): Promise<boolean> => {
    try {
      const reclaimed = await api.cv.reclaim(mode !== "crowd");
      if (!unmountedRef.current && reclaimed.rss_mb > 0) setRssMb(reclaimed.rss_mb);
    } catch {
      // Fall through to status readiness verification
    }

    for (let attempt = 0; attempt < 2; attempt++) {
      if (unmountedRef.current || stopRequestedRef.current) return false;
      try {
        const st = await api.cv.status();
        if (!unmountedRef.current && st.rss_mb > 0) setRssMb(st.rss_mb);
        if (st.is_ready) return true;
      } catch {
        // Retry once after brief yield
      }
      await new Promise((resolve) => setTimeout(resolve, 350));
    }
    return false;
  }, []);

  const runSequentialBatch = useCallback(
    async (reclaimFirst = false) => {
      if (runLockRef.current || savedRecordId || unmountedRef.current) return;
      runLockRef.current = true;
      stopRequestedRef.current = false;
      setPausingAfterCurrent(false);
      setModeNotice(null);
      setMemoryWarning(null);
      setSaveError(null);
      setPhase("running");

      try {
        if (reclaimFirst) {
          setPhase("recovering");
          await ensurePipelineReady(batchMode);
          if (!stopRequestedRef.current && !unmountedRef.current) {
            setPhase("running");
          }
        }

        while (!stopRequestedRef.current && !unmountedRef.current) {
          const nextWaiting = itemsRef.current.find(
            (it) => it.status === "waiting" && it.id !== activeItemIdRef.current
          );
          if (!nextWaiting) {
            if (!unmountedRef.current) setPhase("done");
            break;
          }

          activeItemIdRef.current = nextWaiting.id;
          const outcome = await processSingleItem(nextWaiting, batchMode);
          activeItemIdRef.current = null;

          if (unmountedRef.current) break;

          if (stopRequestedRef.current) {
            setPausingAfterCurrent(false);
            setPhase("paused_user");
            break;
          }

          const hasMoreWaiting = itemsRef.current.some((it) => it.status === "waiting");
          if (hasMoreWaiting && outcome.memoryPressure) {
            setPhase("recovering");
            setMemoryWarning(
              `Server RAM reached ${outcome.rssMb.toFixed(1)} MB (${memoryThresholdMb.toFixed(0)} MB threshold). Reclaiming memory automatically before continuing…`
            );
            const ready = await ensurePipelineReady(batchMode);
            if (unmountedRef.current) break;
            if (stopRequestedRef.current) {
              setPausingAfterCurrent(false);
              setPhase("paused_user");
              break;
            }
            if (!ready) {
              setMemoryWarning(
                "AI backend could not confirm readiness after memory reclaim. Completed counts are preserved — click Resume Queue when ready."
              );
              setPhase("paused_error");
              break;
            }
            setMemoryWarning(null);
            setPhase("running");
          }
        }
      } finally {
        activeItemIdRef.current = null;
        runLockRef.current = false;
        if (!unmountedRef.current) setPausingAfterCurrent(false);
      }
    },
    [batchMode, ensurePipelineReady, memoryThresholdMb, processSingleItem, savedRecordId]
  );

  // Automatically start/continue processing whenever waiting images are queued (no Resume button needed)
  useEffect(() => {
    if (!open || savedRecordId || runLockRef.current || retryingId !== null) return;
    if (phase === "paused_user" || phase === "paused_error") return;
    const hasWaiting = items.some((it) => it.status === "waiting");
    if (hasWaiting) {
      void runSequentialBatch(false);
    }
  }, [open, items, phase, retryingId, savedRecordId, runSequentialBatch]);

  const stopBatch = () => {
    if (!isBusy) return;
    stopRequestedRef.current = true;
    setPausingAfterCurrent(true);
  };

  const retryFailedItem = async (itemId: string) => {
    if (runLockRef.current || savedRecordId || unmountedRef.current) return;
    const target = itemsRef.current.find((it) => it.id === itemId);
    if (!target || target.status !== "failed") return;

    runLockRef.current = true;
    activeItemIdRef.current = itemId;
    setRetryingId(itemId);
    setSaveError(null);
    try {
      await processSingleItem(target, batchMode);
      if (!unmountedRef.current) {
        setPhase((prev) => {
          const stillWaiting = itemsRef.current.some((it) => it.status === "waiting");
          return stillWaiting ? prev : "done";
        });
      }
    } finally {
      activeItemIdRef.current = null;
      runLockRef.current = false;
      if (!unmountedRef.current) setRetryingId(null);
    }
  };

  const handleConfirmAndSave = async () => {
    if (saveLockRef.current || saving || savedRecordId || isBusy) return;
    if (summary.completedCount === 0) return;

    saveLockRef.current = true;
    setSaving(true);
    setSaveError(null);

    try {
      const modeLabel = batchMode === "crowd" ? "Dense Crowd Mode (YOLOv8-head)" : "Standard Mode (YOLOv8n)";
      const total = summary.cumulativeAttendance;
      const rec = await saveRecord({
        ...draft,
        count: total,
        countSource: "ai",
        durationSeconds: elapsedSeconds,
        endedAt: new Date().toISOString(),
        aiMessage: `Batch AI count across ${summary.completedCount} ${
          summary.completedCount === 1 ? "photograph" : "photographs"
        } using ${modeLabel}.`,
      });
      await refreshData().catch(() => undefined);
      setSavedRecordId(rec.id);
      setSavedCount(total);
      onSaved?.(rec);
      setResult(null);
      setDraft(null);
      onClose();
      const params = new URLSearchParams({
        saved: rec.id,
        count: String(total),
        service: rec.serviceName,
      });
      router.replace(`/dashboard?${params.toString()}`);
    } catch (err: any) {
      setSaveError(
        err?.message ||
          "Could not save attendance right now. Your completed image counts are still preserved — please retry saving."
      );
    } finally {
      setSaving(false);
      saveLockRef.current = false;
    }
  };

  const handleRequestClose = () => {
    if (saving) return;
    if (itemsRef.current.length > 0 && !savedRecordId) {
      setConfirmCancelBatch(true);
      return;
    }
    onClose();
  };

  const confirmDiscardBatch = () => {
    stopRequestedRef.current = true;
    for (const item of itemsRef.current) {
      URL.revokeObjectURL(item.previewUrl);
    }
    updateItems(() => []);
    setRejectedFiles([]);
    setModeNotice(null);
    setMemoryWarning(null);
    setSaveError(null);
    setConfirmCancelBatch(false);
    setPausingAfterCurrent(false);
    setPhase("idle");
    onClose();
  };

  return (
    <Modal
      open={open}
      onClose={handleRequestClose}
      size="xl"
      dark
      title="Batch Image Attendance Upload"
      description={
        savedRecordId
          ? "Attendance record confirmed and saved."
          : `Upload up to ${maxBatchLimit} photographs. Images are processed strictly one at a time to protect server memory.`
      }
    >
      {savedRecordId ? (
        <div className="space-y-5 py-4 text-center">
          <span className="mx-auto grid h-16 w-16 place-items-center rounded-full bg-emerald-500/20 text-emerald-400">
            <CheckCircle2 className="h-9 w-9" />
          </span>
          <div>
            <p className="text-4xl font-bold tabular-nums">{savedCount.toLocaleString()}</p>
            <h3 className="mt-2 text-lg font-semibold">Cumulative attendance saved</h3>
            <p className="mt-1 text-sm text-white/65">
              Saved as one attendance record for {draft.serviceName} ({summary.completedCount} processed
              {summary.failedCount > 0 ? `, ${summary.failedCount} failed excluded` : ""}).
            </p>
          </div>
          <div className="flex flex-col gap-2 sm:flex-row sm:justify-center">
            <Link
              href={`/attendance/${savedRecordId}`}
              onClick={onClose}
              className={buttonVariants({ variant: "outline" })}
            >
              View Record
            </Link>
            <Link href="/dashboard" className={buttonVariants()}>
              Back to Dashboard
            </Link>
          </div>
        </div>
      ) : (
        <div className="space-y-4">
          {/* Independent photo counting disclaimer */}
          <div className="flex items-start gap-2.5 rounded-xl border border-sky-400/25 bg-sky-500/10 px-3.5 py-2.5 text-xs text-sky-100">
            <Info className="mt-0.5 h-4 w-4 shrink-0 text-sky-300" />
            <p>
              Each photograph is counted independently. If the same people appear in multiple photographs, they may be counted more than once.
            </p>
          </div>

          {/* Mode selector + Live Cumulative Counter */}
          <div className="grid gap-3 md:grid-cols-[1fr_auto] md:items-stretch">
            <div className="rounded-2xl border border-white/10 bg-white/[0.04] p-3.5">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-xs font-medium uppercase tracking-wider text-white/60">Detection Mode</p>
                {rssMb !== null && (
                  <span
                    className={cn(
                      "rounded-full px-2 py-0.5 text-[11px] font-medium tabular-nums",
                      rssMb >= memoryThresholdMb
                        ? "bg-amber-500/20 text-amber-200"
                        : "bg-white/10 text-white/65"
                    )}
                  >
                    Backend RSS: {rssMb.toFixed(0)} / 512 MB
                  </span>
                )}
              </div>
              <div className="mt-2 grid grid-cols-2 gap-1.5 rounded-xl bg-black/40 p-1 text-xs" role="group" aria-label="Batch detection mode">
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => handleModeSelect("standard")}
                  className={cn(
                    "h-9 rounded-lg px-3 font-medium transition disabled:opacity-50",
                    batchMode === "standard" ? "bg-white text-slate-950" : "text-white/75 hover:text-white"
                  )}
                >
                  Standard (YOLOv8n)
                </button>
                <button
                  type="button"
                  disabled={isBusy}
                  onClick={() => handleModeSelect("crowd")}
                  className={cn(
                    "h-9 rounded-lg px-3 font-medium transition disabled:opacity-50",
                    batchMode === "crowd" ? "bg-brand text-white" : "text-white/75 hover:text-white"
                  )}
                >
                  Dense Crowd (YOLOv8-head)
                </button>
              </div>
              {modeNotice && <p className="mt-2 text-xs text-amber-200/90">{modeNotice}</p>}
            </div>

            <div className="flex min-w-[210px] flex-col justify-center rounded-2xl bg-gradient-to-br from-forest via-forest-800 to-[#166534] px-5 py-3.5 text-center text-white">
              <p className="text-[11px] font-medium uppercase tracking-[0.16em] text-white/75">
                Cumulative Attendance
              </p>
              <p className="mt-0.5 text-4xl font-bold tabular-nums" data-testid="batch-cumulative-total">
                {summary.cumulativeAttendance.toLocaleString()}
              </p>
              <p className="mt-0.5 text-xs text-white/75">
                {summary.completedCount} of {summary.totalSelected} counted
              </p>
            </div>
          </div>

          {/* Dropzone / file selector */}
          <div
            onDragOver={(e) => {
              e.preventDefault();
              if (!savedRecordId && items.length < maxBatchLimit) setIsDragging(true);
            }}
            onDragLeave={() => setIsDragging(false)}
            onDrop={(e) => {
              e.preventDefault();
              setIsDragging(false);
              if (!savedRecordId && e.dataTransfer.files?.length) {
                addFiles(e.dataTransfer.files);
              }
            }}
            className={cn(
              "flex flex-col items-center justify-center rounded-2xl border-2 border-dashed px-4 py-5 text-center transition",
              isDragging
                ? "border-brand bg-brand/15"
                : "border-white/20 bg-white/[0.03] hover:border-white/35"
            )}
          >
            <UploadCloud className="h-7 w-7 text-emerald-300" />
            <p className="mt-2 text-sm font-medium">
              Drag &amp; drop congregation photos here, or select multiple files to count automatically
            </p>
            <p className="mt-1 text-xs text-white/55">
              JPG, JPEG, PNG, WEBP • Up to {maxBatchLimit} photos per batch • Max 20 MB raw (auto-scaled &gt;1.5 MB)
            </p>
            <div className="mt-3 flex flex-wrap justify-center gap-2">
              <button
                type="button"
                disabled={Boolean(savedRecordId) || items.length >= maxBatchLimit}
                onClick={() => fileInputRef.current?.click()}
                className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-white/15 px-3.5 text-xs font-medium hover:bg-white/25 disabled:opacity-50"
              >
                <ImagePlus className="h-4 w-4" />
                Select Photos ({items.length}/{maxBatchLimit})
              </button>
              {items.length > 0 && !isBusy && (
                <button
                  type="button"
                  onClick={clearAllItems}
                  className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-white/10 px-3 text-xs font-medium text-white/80 hover:bg-white/15"
                >
                  Clear All
                </button>
              )}
            </div>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept=".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"
              className="hidden"
              onChange={(e) => {
                if (e.target.files?.length) addFiles(e.target.files);
                e.target.value = "";
              }}
            />
          </div>

          {/* Rejected files warning */}
          {rejectedFiles.length > 0 && (
            <div className="rounded-xl border border-amber-400/30 bg-amber-500/10 p-3 text-xs text-amber-100">
              <div className="flex items-center justify-between gap-2 font-medium text-amber-200">
                <span>{rejectedFiles.length} file(s) skipped</span>
                <button
                  type="button"
                  onClick={() => setRejectedFiles([])}
                  className="underline hover:no-underline"
                >
                  Dismiss
                </button>
              </div>
              <ul className="mt-1.5 space-y-0.5 text-amber-100/85">
                {rejectedFiles.slice(0, 5).map((r, idx) => (
                  <li key={`${r.fileName}-${idx}`}>
                    <span className="font-medium">{r.fileName}:</span> {r.reason}
                  </li>
                ))}
                {rejectedFiles.length > 5 && <li>…and {rejectedFiles.length - 5} more</li>}
              </ul>
            </div>
          )}

          {/* Automatic memory recovery / interruption banner */}
          {memoryWarning && (
            <div className="flex items-start gap-2.5 rounded-xl border border-amber-400/40 bg-amber-500/15 p-3.5 text-xs text-amber-100">
              <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-amber-300" />
              <div className="space-y-1">
                <p className="font-semibold text-amber-200">
                  {phase === "recovering" ? "Automatic Memory Recovery" : "Queue Recovery Notice"}
                </p>
                <p>{memoryWarning}</p>
              </div>
            </div>
          )}

          {/* Batch progress bar & deliberate Pause/Resume controls */}
          {items.length > 0 && (
            <div className="space-y-2 rounded-2xl border border-white/10 bg-white/[0.04] p-3.5" data-testid="batch-queue-status">
              <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
                <span className="font-medium text-white/90">
                  {phase === "running"
                    ? `Processing image ${activeItemIdx} of ${summary.totalSelected}`
                    : phase === "recovering"
                      ? `Preparing image ${activeItemIdx} of ${summary.totalSelected}…`
                      : phase === "paused_user"
                        ? `Queue paused (${summary.waitingCount} remaining)`
                        : phase === "paused_error"
                          ? `Queue interrupted (${summary.waitingCount} remaining)`
                          : `Batch Completed: ${summary.completedCount} of ${summary.totalSelected} succeeded${
                              summary.failedCount > 0 ? `, ${summary.failedCount} failed` : ""
                            }`}
                </span>
                <span className="tabular-nums text-white/65">
                  Completed: {summary.completedCount} of {summary.totalSelected} • Failed: {summary.failedCount} of {summary.totalSelected} ({progressPct}%)
                </span>
              </div>
              <div className="h-2 w-full overflow-hidden rounded-full bg-white/10">
                <div
                  className="h-full rounded-full bg-brand transition-all duration-300"
                  style={{ width: `${progressPct}%` }}
                />
              </div>

              {(phase === "running" || phase === "recovering" || ((phase === "paused_user" || phase === "paused_error") && summary.waitingCount > 0)) && (
                <div className="flex flex-wrap items-center gap-2 pt-1">
                  {phase === "running" || phase === "recovering" ? (
                    <button
                      type="button"
                      disabled={pausingAfterCurrent}
                      onClick={stopBatch}
                      className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-amber-500 px-3.5 text-xs font-semibold text-slate-950 hover:bg-amber-400 disabled:opacity-60"
                    >
                      <Square className="h-3.5 w-3.5" fill="currentColor" />
                      {pausingAfterCurrent ? "Pausing After Current Image…" : "Pause Queue"}
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={retryingId !== null}
                      onClick={() => void runSequentialBatch(phase === "paused_error")}
                      className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-brand px-4 text-xs font-semibold text-white hover:bg-brand-dark disabled:opacity-50"
                    >
                      <PauseCircle className="h-4 w-4" />
                      Resume Queue ({summary.waitingCount} left)
                    </button>
                  )}
                </div>
              )}
            </div>
          )}

          {/* Gallery of selected images */}
          {items.length > 0 && (
            <div className="grid max-h-[340px] gap-3 overflow-y-auto pr-1 sm:grid-cols-2 lg:grid-cols-3">
              {items.map((item, idx) => (
                <div
                  key={item.id}
                  className={cn(
                    "flex flex-col overflow-hidden rounded-xl border bg-white/[0.04]",
                    item.status === "completed"
                      ? "border-emerald-500/35"
                      : item.status === "failed"
                        ? "border-red-400/40"
                        : item.status === "processing"
                          ? "border-sky-400/50"
                          : "border-white/10"
                  )}
                >
                  <div className="relative h-28 w-full bg-black">
                    <img
                      src={item.previewUrl}
                      alt={item.fileName}
                      className="h-full w-full object-cover"
                    />
                    <span className="absolute left-2 top-2 rounded bg-black/70 px-1.5 py-0.5 text-[10px] font-semibold text-white">
                      #{idx + 1}
                    </span>
                    <div className="absolute right-2 top-2">
                      {item.status === "waiting" && <Badge tone="slate">Waiting</Badge>}
                      {item.status === "processing" && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-sky-500/90 px-2 py-0.5 text-[11px] font-medium text-white">
                          <Loader2 className="h-3 w-3 animate-spin" />
                          Processing
                        </span>
                      )}
                      {item.status === "completed" && <Badge tone="green">Completed</Badge>}
                      {item.status === "failed" && (
                        <span className="inline-flex items-center gap-1 rounded-full bg-red-500/90 px-2 py-0.5 text-[11px] font-medium text-white">
                          <XCircle className="h-3 w-3" />
                          Failed
                        </span>
                      )}
                    </div>
                  </div>

                  <div className="flex flex-1 flex-col justify-between gap-2 p-2.5 text-xs">
                    <div>
                      <p className="truncate font-medium text-white/90" title={item.fileName}>
                        {item.fileName}
                      </p>
                      <p className="text-[11px] text-white/50">
                        {(item.fileSize / 1024).toFixed(0)} KB
                      </p>

                      {item.status === "completed" && item.count !== null && (
                        <p className="mt-1.5 font-semibold text-emerald-300 tabular-nums">
                          {item.count.toLocaleString()} {item.count === 1 ? "person" : "people"}
                          {item.confidence !== null && (
                            <span className="ml-1.5 font-normal text-white/60">
                              ({Math.round(item.confidence * 100)}%)
                            </span>
                          )}
                        </p>
                      )}

                      {item.status === "failed" && (
                        <p className="mt-1.5 line-clamp-2 text-[11px] text-red-300">
                          {item.error || "Detection failed."}
                        </p>
                      )}
                    </div>

                    <div className="flex items-center justify-between gap-1.5 border-t border-white/10 pt-2">
                      <div className="flex items-center gap-1">
                        {item.status === "failed" && (
                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() => void retryFailedItem(item.id)}
                            className="inline-flex h-7 items-center gap-1 rounded-md bg-white/15 px-2 text-[11px] font-medium hover:bg-white/25 disabled:opacity-40"
                          >
                            {retryingId === item.id ? (
                              <Loader2 className="h-3 w-3 animate-spin" />
                            ) : (
                              <RotateCcw className="h-3 w-3" />
                            )}
                            Retry
                          </button>
                        )}
                        {item.status === "completed" && item.annotatedImage && (
                          <button
                            type="button"
                            onClick={() => setPreviewAnnotatedItem(item)}
                            className="inline-flex h-7 items-center gap-1 rounded-md bg-white/10 px-2 text-[11px] font-medium hover:bg-white/20"
                          >
                            <Eye className="h-3 w-3" />
                            Boxes
                          </button>
                        )}
                      </div>

                      <button
                        type="button"
                        disabled={item.status === "processing"}
                        onClick={() => removeItem(item.id)}
                        aria-label={`Remove ${item.fileName}`}
                        className="inline-flex h-7 w-7 items-center justify-center rounded-md text-white/60 hover:bg-red-500/20 hover:text-red-300 disabled:opacity-30"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>
                </div>
              ))}
            </div>
          )}

          {/* Annotated bounding-box inspection preview */}
          {previewAnnotatedItem?.annotatedImage && (
            <div className="rounded-xl border border-emerald-500/35 bg-black/60 p-3">
              <div className="mb-2 flex items-center justify-between text-xs">
                <span className="font-medium text-emerald-300">
                  {previewAnnotatedItem.fileName} — {previewAnnotatedItem.count} detected (
                  {previewAnnotatedItem.modeUsed === "crowd" ? "Dense Crowd" : "Standard"})
                </span>
                <button
                  type="button"
                  onClick={() => setPreviewAnnotatedItem(null)}
                  className="text-white/65 hover:text-white"
                >
                  Close preview
                </button>
              </div>
              <img
                src={previewAnnotatedItem.annotatedImage}
                alt={`Annotated detections for ${previewAnnotatedItem.fileName}`}
                className="max-h-56 w-full rounded-lg object-contain bg-black"
              />
            </div>
          )}

          {/* Batch summary & save footer */}
          {summary.completedCount > 0 && !isBusy && (
            <div className="space-y-3 rounded-2xl border border-white/15 bg-white/[0.05] p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-sm font-semibold">Batch Summary</h3>
                <span className="rounded-full bg-white/10 px-2.5 py-0.5 text-[11px] font-medium text-white/80">
                  {batchMode === "crowd" ? "Dense Crowd (YOLOv8-head)" : "Standard (YOLOv8n)"}
                </span>
              </div>
              <div className="grid grid-cols-2 gap-2 text-center text-xs sm:grid-cols-4">
                <div className="rounded-lg bg-black/30 p-2">
                  <p className="text-white/55">Selected</p>
                  <p className="mt-0.5 text-base font-bold tabular-nums">{summary.totalSelected}</p>
                </div>
                <div className="rounded-lg bg-black/30 p-2">
                  <p className="text-white/55">Completed</p>
                  <p className="mt-0.5 text-base font-bold text-emerald-300 tabular-nums">
                    {summary.completedCount}
                  </p>
                </div>
                <div className="rounded-lg bg-black/30 p-2">
                  <p className="text-white/55">Failed</p>
                  <p className="mt-0.5 text-base font-bold text-red-300 tabular-nums">
                    {summary.failedCount}
                  </p>
                </div>
                <div className="rounded-lg bg-emerald-500/15 p-2">
                  <p className="text-emerald-200/80">Cumulative</p>
                  <p className="mt-0.5 text-base font-bold text-emerald-300 tabular-nums">
                    {summary.cumulativeAttendance.toLocaleString()}
                  </p>
                </div>
              </div>

              {summary.failedCount > 0 && (
                <p className="flex items-center gap-1.5 text-xs text-amber-200">
                  <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
                  Failed photos are excluded from the total. You can retry them above or confirm the {summary.completedCount} completed count(s).
                </p>
              )}

              {saveError && (
                <div className="flex items-center gap-2 rounded-lg border border-red-400/40 bg-red-500/15 px-3 py-2 text-xs text-red-200">
                  <RefreshCw className="h-3.5 w-3.5 shrink-0" />
                  <span>{saveError}</span>
                </div>
              )}
            </div>
          )}

          {confirmCancelBatch && (
            <div className="flex flex-wrap items-center justify-between gap-3 rounded-xl border border-red-400/40 bg-red-500/15 px-4 py-3 text-xs text-red-100">
              <span>Discard this batch and its counted results? No attendance record will be saved.</span>
              <div className="flex items-center gap-2">
                <button
                  type="button"
                  onClick={() => setConfirmCancelBatch(false)}
                  className="rounded-lg bg-white/15 px-3 py-1.5 font-medium text-white hover:bg-white/25"
                >
                  Keep Batch
                </button>
                <button
                  type="button"
                  onClick={confirmDiscardBatch}
                  className="rounded-lg bg-red-600 px-3 py-1.5 font-semibold text-white hover:bg-red-500"
                >
                  Discard &amp; Cancel
                </button>
              </div>
            </div>
          )}

          {/* Footer actions */}
          <div className="flex flex-col-reverse gap-2 pt-1 sm:flex-row sm:justify-end">
            <button
              type="button"
              disabled={saving}
              onClick={handleRequestClose}
              className="h-11 rounded-xl bg-white/10 px-5 text-sm font-medium hover:bg-white/15 disabled:opacity-50"
            >
              Cancel Batch
            </button>
            <button
              type="button"
              disabled={isBusy || saving || summary.completedCount === 0}
              onClick={() => void handleConfirmAndSave()}
              className="inline-flex h-11 items-center justify-center gap-2 rounded-xl bg-brand px-5 text-sm font-semibold text-white hover:bg-brand-dark disabled:cursor-not-allowed disabled:opacity-45"
            >
              {saving ? (
                <>
                  <Loader2 className="h-4 w-4 animate-spin" />
                  Saving Attendance…
                </>
              ) : (
                <>
                  <CheckCircle2 className="h-4 w-4" />
                  Confirm &amp; Save Attendance ({summary.cumulativeAttendance.toLocaleString()})
                </>
              )}
            </button>
          </div>
        </div>
      )}
    </Modal>
  );
}
