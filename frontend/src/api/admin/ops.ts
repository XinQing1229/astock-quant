import type { components } from "../types";
import { requestJson } from "../http";

type AsyncJobRecord = components["schemas"]["AsyncJobRecord"];
type DataHealthResponse = components["schemas"]["DataHealthResponse"];
type DataQualityReport = components["schemas"]["DataQualityReport"];
type BackupFileEntry = components["schemas"]["BackupFileEntry"];
type DataRestoreResponse = components["schemas"]["DataRestoreResponse"];
type AdminJobSubmitRequest = components["schemas"]["AdminJobSubmitRequest"];
type AdminJobSubmitResponse = components["schemas"]["AdminJobSubmitResponse"];


export function fetchAdminDataHealth(signal?: AbortSignal): Promise<DataHealthResponse> {
  return requestJson<DataHealthResponse>("/api/admin/data/health", { signal });
}

export function fetchAdminDataAudit(
  mode: "database" | "preclose" = "database",
  signal?: AbortSignal
): Promise<DataQualityReport> {
  return requestJson<DataQualityReport>(`/api/admin/data/audit?mode=${mode}`, {
    signal,
  });
}

export function fetchAdminBackups(signal?: AbortSignal): Promise<BackupFileEntry[]> {
  return requestJson<BackupFileEntry[]>("/api/admin/data/backups", { signal });
}

export function createAdminBackup(): Promise<BackupFileEntry> {
  return requestJson<BackupFileEntry>("/api/admin/data/backup", {
    method: "POST",
  });
}

export function restoreAdminDatabase(backupPath: string): Promise<DataRestoreResponse> {
  return requestJson<DataRestoreResponse>("/api/admin/data/restore", {
    method: "POST",
    body: JSON.stringify({ backup_path: backupPath }),
  });
}

export function fetchAdminJobs(limit = 50, signal?: AbortSignal): Promise<AsyncJobRecord[]> {
  return requestJson<AsyncJobRecord[]>(`/api/admin/jobs?limit=${limit}`, {
    signal,
  });
}

export function submitAdminJob(body: AdminJobSubmitRequest): Promise<AdminJobSubmitResponse> {
  return requestJson<AdminJobSubmitResponse>("/api/admin/jobs", {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function cancelAdminJob(jobId: string): Promise<{ job_id: string; cancelled: boolean }> {
  return requestJson(`/api/admin/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
  });
}

// ---------- Admin Dual-Ledger & Multi-Paper Accounts ----------

export function fetchAdminJob(jobId: string, signal?: AbortSignal): Promise<AsyncJobRecord> {
  return requestJson<AsyncJobRecord>(`/api/admin/jobs/${encodeURIComponent(jobId)}`, { signal });
}
