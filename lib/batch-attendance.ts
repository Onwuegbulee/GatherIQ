import type { DetectionMode } from "@/hooks/use-attendance-session";

export const MAX_BATCH_IMAGES = (() => {
  const parsed = Number(process.env.NEXT_PUBLIC_MAX_BATCH_IMAGES ?? "15");
  return Number.isFinite(parsed) && parsed >= 1 ? Math.floor(parsed) : 15;
})();

export const MAX_RAW_IMAGE_BYTES = 20 * 1024 * 1024; // 20 MB browser decode cap
export const MAX_UPLOAD_IMAGE_BYTES = 5 * 1024 * 1024; // 5 MB backend cap
export const MAX_IMAGE_DIMENSION = 8192;
export const CLIENT_DOWNSCALE_THRESHOLD_BYTES = 1_500_000;
export const CLIENT_MAX_DIM = 1280;

const ALLOWED_MIME_TYPES = new Set(["image/jpeg", "image/jpg", "image/png", "image/webp"]);
const ALLOWED_EXTENSION_RE = /\.(jpe?g|png|webp)$/i;

export type BatchImageStatus = "waiting" | "processing" | "completed" | "failed";

export interface BatchImageItem {
  id: string;
  signature: string;
  file: File;
  fileName: string;
  fileSize: number;
  previewUrl: string;
  status: BatchImageStatus;
  count: number | null;
  confidence: number | null;
  latencyMs: number | null;
  annotatedImage: string | null;
  error: string | null;
  message: string | null;
  modeUsed: DetectionMode | null;
}

export interface RejectedBatchFile {
  fileName: string;
  reason: string;
}

export interface BatchSummary {
  totalSelected: number;
  completedCount: number;
  failedCount: number;
  waitingCount: number;
  processingCount: number;
  cumulativeAttendance: number;
}

export function getFileSignature(file: Pick<File, "name" | "size" | "lastModified">): string {
  return `${file.name}::${file.size}::${file.lastModified}`;
}

export function isSupportedImageFile(file: Pick<File, "name" | "type">): boolean {
  const mime = (file.type || "").toLowerCase().trim();
  if (mime && ALLOWED_MIME_TYPES.has(mime)) return true;
  if (!mime && ALLOWED_EXTENSION_RE.test(file.name)) return true;
  // Some mobile pickers provide generic mime or mismatched casing with valid extension
  return ALLOWED_EXTENSION_RE.test(file.name);
}

export function validateBatchFiles(
  incomingFiles: File[],
  existingItems: Pick<BatchImageItem, "signature">[],
  maxBatch: number = MAX_BATCH_IMAGES
): { accepted: File[]; rejected: RejectedBatchFile[] } {
  const seenSignatures = new Set(existingItems.map((item) => item.signature));
  const accepted: File[] = [];
  const rejected: RejectedBatchFile[] = [];

  for (const file of incomingFiles) {
    if (!isSupportedImageFile(file)) {
      rejected.push({
        fileName: file.name,
        reason: "Unsupported file type. Upload JPG, JPEG, PNG, or WEBP images only.",
      });
      continue;
    }

    if (file.size <= 0) {
      rejected.push({
        fileName: file.name,
        reason: "File is empty (0 bytes).",
      });
      continue;
    }

    if (file.size > MAX_RAW_IMAGE_BYTES) {
      rejected.push({
        fileName: file.name,
        reason: `File exceeds the ${(MAX_RAW_IMAGE_BYTES / (1024 * 1024)).toFixed(0)} MB maximum upload limit.`,
      });
      continue;
    }

    const sig = getFileSignature(file);
    if (seenSignatures.has(sig)) {
      rejected.push({
        fileName: file.name,
        reason: "Duplicate image skipped to prevent double-counting.",
      });
      continue;
    }

    if (existingItems.length + accepted.length >= maxBatch) {
      rejected.push({
        fileName: file.name,
        reason: `Batch limit of ${maxBatch} images reached.`,
      });
      continue;
    }

    seenSignatures.add(sig);
    accepted.push(file);
  }

  return { accepted, rejected };
}

export function calculateCumulativeAttendance(items: Pick<BatchImageItem, "status" | "count">[]): number {
  let total = 0;
  for (const item of items) {
    if (item.status === "completed" && typeof item.count === "number" && Number.isFinite(item.count)) {
      total += Math.max(0, Math.round(item.count));
    }
  }
  return total;
}

export function summarizeBatch(items: Pick<BatchImageItem, "status" | "count">[]): BatchSummary {
  let completedCount = 0;
  let failedCount = 0;
  let waitingCount = 0;
  let processingCount = 0;

  for (const item of items) {
    if (item.status === "completed") completedCount += 1;
    else if (item.status === "failed") failedCount += 1;
    else if (item.status === "processing") processingCount += 1;
    else waitingCount += 1;
  }

  return {
    totalSelected: items.length,
    completedCount,
    failedCount,
    waitingCount,
    processingCount,
    cumulativeAttendance: calculateCumulativeAttendance(items),
  };
}

export function resetBatchItemsForMode(items: BatchImageItem[]): BatchImageItem[] {
  return items.map((item) => ({
    ...item,
    status: "waiting",
    count: null,
    confidence: null,
    latencyMs: null,
    annotatedImage: null,
    error: null,
    message: null,
    modeUsed: null,
  }));
}

function readFileAsDataUrl(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") resolve(reader.result);
      else reject(new Error("Could not read image file."));
    };
    reader.onerror = () => reject(new Error("Failed to read image file."));
    reader.readAsDataURL(file);
  });
}

function estimateBase64Bytes(dataUrl: string): number {
  const commaIdx = dataUrl.indexOf(",");
  const b64 = commaIdx >= 0 ? dataUrl.slice(commaIdx + 1) : dataUrl;
  return Math.floor((b64.length * 3) / 4);
}

/**
 * Decode and downscale a single batch image on demand right before upload so the
 * browser and backend never hold multiple full-resolution images simultaneously.
 */
export async function prepareImageForUpload(file: File): Promise<string> {
  if (file.size <= 0) {
    throw new Error("Empty image file.");
  }
  if (file.size > MAX_RAW_IMAGE_BYTES) {
    throw new Error("Image file exceeds the 20 MB upload limit.");
  }

  if (typeof createImageBitmap === "function") {
    let bitmap: ImageBitmap | null = null;
    try {
      bitmap = await createImageBitmap(file);
      const { width, height } = bitmap;
      if (width <= 0 || height <= 0) {
        throw new Error("Invalid image dimensions.");
      }
      if (width > MAX_IMAGE_DIMENSION || height > MAX_IMAGE_DIMENSION) {
        throw new Error(
          `Image dimensions (${width}×${height}) exceed the ${MAX_IMAGE_DIMENSION}px safety limit.`
        );
      }

      if (file.size > CLIENT_DOWNSCALE_THRESHOLD_BYTES) {
        const scale = Math.min(1, CLIENT_MAX_DIM / Math.max(width, height));
        const canvas = document.createElement("canvas");
        canvas.width = Math.max(1, Math.round(width * scale));
        canvas.height = Math.max(1, Math.round(height * scale));
        const ctx = canvas.getContext("2d");
        if (ctx) {
          ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
          const dataUrl = canvas.toDataURL("image/jpeg", 0.88);
          canvas.width = 0;
          canvas.height = 0;
          if (estimateBase64Bytes(dataUrl) > MAX_UPLOAD_IMAGE_BYTES) {
            throw new Error("Processed image still exceeds the 5 MB backend upload limit.");
          }
          return dataUrl;
        }
      }
    } catch (err: any) {
      if (err instanceof Error && (err.message.includes("safety limit") || err.message.includes("5 MB") || err.message.includes("Invalid image dimensions"))) {
        throw err;
      }
      throw new Error("Corrupt or unreadable image file.");
    } finally {
      bitmap?.close();
    }
  }

  const rawDataUrl = await readFileAsDataUrl(file);
  if (estimateBase64Bytes(rawDataUrl) > MAX_UPLOAD_IMAGE_BYTES) {
    throw new Error("Image exceeds the 5 MB backend upload limit.");
  }
  return rawDataUrl;
}
